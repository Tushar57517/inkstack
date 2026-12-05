from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import OperationalError, ProgrammingError, connections
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITransactionTestCase

from account.models import UserProfile
from articles.models import Article, FeedEntry, OutboxEvent, ProcessedEvent, Tag
from comments.models import Comment
from inkstack.db_routing import (
    PrimaryReplicaRouter,
    execute_with_replica_fallback,
    get_read_db_alias,
    is_replica_connection_error,
    primary_only,
)
from social.models import Follow

User = get_user_model()


class Phase6DatabaseScalingTests(APITransactionTestCase):
    databases = "__all__"

    def setUp(self):
        cache.clear()
        self.alice = User.objects.create_user(
            username="alice", email="alice@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.alice, bio="Systems author")

        self.bob = User.objects.create_user(
            username="bob", email="bob@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.bob, bio="Reader")

        self.tag = Tag.objects.create(name="postgres", slug="postgres")
        self.published = Article.objects.create(
            author=self.alice,
            title="PgBouncer Transaction Pooling",
            content="Detailed guide on pooling and replicas.",
            status=Article.Status.PUBLISHED,
            published_at=timezone.now(),
        )
        self.published.tags.add(self.tag)

        self.draft = Article.objects.create(
            author=self.alice,
            title="Unpublished Draft Post",
            content="Secret draft text.",
            status=Article.Status.DRAFT,
        )

    def tearDown(self):
        cache.clear()

    # --- 1. Database Configuration & Migration Routing ---

    def test_database_aliases_pgbouncer_options_and_migration_routing(self):
        default_cfg = connections.databases["default"]
        replica_cfg = connections.databases["replica"]

        self.assertEqual(default_cfg["CONN_MAX_AGE"], 0)
        self.assertEqual(replica_cfg["CONN_MAX_AGE"], 0)
        self.assertTrue(default_cfg["DISABLE_SERVER_SIDE_CURSORS"])
        self.assertTrue(replica_cfg["DISABLE_SERVER_SIDE_CURSORS"])
        self.assertIsNone(default_cfg["OPTIONS"]["prepare_threshold"])
        self.assertIsNone(replica_cfg["OPTIONS"]["prepare_threshold"])

        router = PrimaryReplicaRouter()
        self.assertTrue(router.allow_migrate("default", "articles"))
        self.assertFalse(router.allow_migrate("replica", "articles"))
        self.assertEqual(router.db_for_write(Article), "default")
        self.assertEqual(router.db_for_read(Article), "default")
        self.assertEqual(router.db_for_read(OutboxEvent), "default")
        self.assertEqual(router.db_for_read(ProcessedEvent), "default")

    def test_primary_only_context_and_disabled_replica_setting(self):
        self.assertEqual(get_read_db_alias(), "replica")
        with primary_only():
            self.assertEqual(get_read_db_alias(), "default")
        self.assertEqual(get_read_db_alias(), "replica")

        with override_settings(REPLICA_READS_ENABLED=False):
            self.assertEqual(get_read_db_alias(), "default")

    # --- 2. Explicit Replica Routing for Eligible Public Reads ---

    def test_eligible_public_endpoints_route_to_replica(self):
        Comment.objects.create(
            article=self.published,
            author=self.bob,
            content="Helpful explanation!",
        )

        endpoints = [
            reverse("global-feed"),
            reverse("article-list-create"),
            reverse("article-detail", kwargs={"slug": self.published.slug}),
            reverse("public-profile", kwargs={"username": "alice"}),
            f"{reverse('article-list-create')}?author=alice",
            reverse("tag-list"),
            reverse("tag-articles", kwargs={"slug": "postgres"}),
            reverse("article-comments", kwargs={"slug": self.published.slug}),
        ]

        for url in endpoints:
            cache.clear()
            used_aliases = []

            def spy_fallback(fn, *, operation):
                def wrapped(db):
                    used_aliases.append(db)
                    return fn(db)

                return execute_with_replica_fallback(wrapped, operation=operation)

            with patch(
                "articles.views.execute_with_replica_fallback", side_effect=spy_fallback
            ), patch(
                "account.views.execute_with_replica_fallback", side_effect=spy_fallback
            ), patch(
                "comments.views.execute_with_replica_fallback", side_effect=spy_fallback
            ):
                res = self.client.get(url)
                self.assertEqual(res.status_code, status.HTTP_200_OK, msg=f"Failed for {url}")
                self.assertIn("replica", used_aliases, msg=f"Expected replica read for {url}")

    # --- 3. Consistency-Sensitive Endpoints & Draft Privacy ---

    def test_following_feed_and_draft_access_remain_on_primary(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        call_command("backfill_feeds", stdout=StringIO())

        self.client.force_authenticate(user=self.bob)
        with patch(
            "articles.views.execute_with_replica_fallback",
            side_effect=AssertionError("Following feed must not use replica"),
        ):
            res = self.client.get(reverse("following-feed"))
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            self.assertEqual(len(res.data["results"]), 1)

        # Draft article must never be visible publicly and remains accessible to author
        self.client.force_authenticate(user=None)
        anon_draft = self.client.get(
            reverse("article-detail", kwargs={"slug": self.draft.slug})
        )
        self.assertEqual(anon_draft.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(user=self.alice)
        author_draft = self.client.get(
            reverse("article-detail", kwargs={"slug": self.draft.slug})
        )
        self.assertEqual(author_draft.status_code, status.HTTP_200_OK)

    def test_read_after_write_publish_and_follow_consistency(self):
        # Publish draft and immediately fetch detail
        self.client.force_authenticate(user=self.alice)
        pub_res = self.client.post(
            reverse("article-publish", kwargs={"slug": self.draft.slug})
        )
        self.assertEqual(pub_res.status_code, status.HTTP_200_OK)

        detail_res = self.client.get(
            reverse("article-detail", kwargs={"slug": self.draft.slug})
        )
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data["status"], "published")

        # Follow Alice and immediately verify following feed on primary
        self.client.force_authenticate(user=self.bob)
        follow_res = self.client.post(
            reverse("user-follow", kwargs={"username": "alice"})
        )
        self.assertEqual(follow_res.status_code, status.HTTP_201_CREATED)

        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            call_command("dispatch_outbox", stdout=StringIO())

        feed_res = self.client.get(reverse("following-feed"))
        self.assertEqual(feed_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(feed_res.data["results"]), 2)

    # --- 4. Replica Failure Fallback & Error Classification ---

    def test_replica_connection_failure_falls_back_to_primary_and_logs(self):
        attempts = []

        def flaky_read(db_alias: str):
            attempts.append(db_alias)
            if db_alias == "replica":
                raise OperationalError("could not connect to server: Connection refused")
            return Article.objects.using(db_alias).get(pk=self.published.pk).title

        with self.assertLogs("inkstack.db_routing", level="WARNING") as captured_logs:
            title = execute_with_replica_fallback(flaky_read, operation="test_public_read")

        self.assertEqual(title, self.published.title)
        self.assertEqual(attempts, ["replica", "default"])
        self.assertTrue(any("falling back to primary" in msg for msg in captured_logs.output))

    def test_programming_errors_are_not_masked_as_replica_outages(self):
        self.assertFalse(is_replica_connection_error(ProgrammingError("syntax error at or near")))

        attempts = []

        def buggy_query(db_alias: str):
            attempts.append(db_alias)
            raise ProgrammingError("column articles_article.nonexistent does not exist")

        with self.assertRaises(ProgrammingError):
            execute_with_replica_fallback(buggy_query, operation="buggy_query")

        self.assertEqual(attempts, ["replica"])

    def test_primary_failure_still_propagates_after_replica_fallback(self):
        def both_down(db_alias: str):
            raise OperationalError("could not connect to server: Connection refused")

        with self.assertRaises(OperationalError):
            execute_with_replica_fallback(both_down, operation="both_down")

    # --- 5. Outbox & ProcessedEvent Retention Cleanup ---

    def test_retention_cleanup_preserves_pending_and_failed_events(self):
        now = timezone.now()
        old_published = OutboxEvent.objects.create(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_type="article",
            aggregate_id="1",
            payload={"article_id": 1},
            status=OutboxEvent.Status.PUBLISHED,
            published_at=now - timedelta(days=20),
        )
        recent_published = OutboxEvent.objects.create(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_type="article",
            aggregate_id="2",
            payload={"article_id": 2},
            status=OutboxEvent.Status.PUBLISHED,
            published_at=now - timedelta(days=2),
        )
        old_pending = OutboxEvent.objects.create(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_type="article",
            aggregate_id="3",
            payload={"article_id": 3},
            status=OutboxEvent.Status.PENDING,
        )
        old_failed = OutboxEvent.objects.create(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_type="article",
            aggregate_id="4",
            payload={"article_id": 4},
            status=OutboxEvent.Status.FAILED,
        )

        old_proc = ProcessedEvent.objects.create(
            event_id=old_published.id,
            consumer_name="articles.generate_article_feed",
        )
        ProcessedEvent.objects.filter(pk=old_proc.pk).update(
            processed_at=now - timedelta(days=45)
        )
        recent_proc = ProcessedEvent.objects.create(
            event_id=recent_published.id,
            consumer_name="articles.generate_article_feed",
        )

        call_command("cleanup_outbox_retention", stdout=StringIO())

        self.assertFalse(OutboxEvent.objects.filter(pk=old_published.pk).exists())
        self.assertTrue(OutboxEvent.objects.filter(pk=recent_published.pk).exists())
        self.assertTrue(OutboxEvent.objects.filter(pk=old_pending.pk).exists())
        self.assertTrue(OutboxEvent.objects.filter(pk=old_failed.pk).exists())
        self.assertFalse(ProcessedEvent.objects.filter(pk=old_proc.pk).exists())
        self.assertTrue(ProcessedEvent.objects.filter(pk=recent_proc.pk).exists())