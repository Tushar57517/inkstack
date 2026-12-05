import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import OperationalError, connections
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework import status
from rest_framework.test import APITransactionTestCase

from account.models import UserProfile
from articles.models import Article, FeedEntry, OutboxEvent, ProcessedEvent, Tag
from articles.services.feed_service import publish_article_with_outbox
from articles.services.outbox_dispatcher import (
    claim_outbox_batch,
    dispatch_outbox_batch,
)
from articles.tasks import (
    PermanentTaskError,
    generate_article_feed,
    remove_article_feed,
)
from social.models import Follow

from celery.exceptions import Retry

User = get_user_model()


class Phase5AsyncOutboxAndCeleryTests(APITransactionTestCase):
    databases = "__all__"
    
    def setUp(self):
        cache.clear()
        self.alice = User.objects.create_user(
            username="alice", email="alice@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.alice)

        self.bob = User.objects.create_user(
            username="bob", email="bob@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.bob)

        self.charlie = User.objects.create_user(
            username="charlie", email="charlie@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.charlie)

        self.tag_backend = Tag.objects.create(name="backend", slug="backend")
        self.following_feed_url = reverse("following-feed")
        self.global_feed_url = reverse("global-feed")

    def tearDown(self):
        cache.clear()

    def _create_draft(self, author, title: str) -> Article:
        art = Article.objects.create(
            author=author,
            title=title,
            content=f"Content for {title}",
        )
        art.tags.set([self.tag_backend])
        return art

    # --- 1. Transactional Outbox & Rollback Tests ---

    def test_publish_commits_outbox_event_without_blocking_on_fanout(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        draft = self._create_draft(self.alice, "Async Fanout Article")

        self.client.force_authenticate(user=self.alice)
        res = self.client.post(reverse("article-publish", kwargs={"slug": draft.slug}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        draft.refresh_from_db()
        self.assertEqual(draft.status, Article.Status.PUBLISHED)
        self.assertEqual(draft.publication_version, 1)

        # FeedEntry rows must NOT be created synchronously during HTTP request
        self.assertEqual(FeedEntry.objects.filter(article=draft).count(), 0)

        # OutboxEvent committed atomically with status=pending
        event = OutboxEvent.objects.get(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_id=str(draft.id),
        )
        self.assertEqual(event.status, OutboxEvent.Status.PENDING)
        self.assertEqual(event.payload["article_id"], draft.id)
        self.assertEqual(event.payload["publication_version"], 1)

    def test_transaction_rollback_rolls_back_both_article_and_outbox_event(self):
        draft = self._create_draft(self.alice, "Rollback Test Article")
        initial_outbox_count = OutboxEvent.objects.count()

        with patch(
            "articles.services.feed_service.OutboxEvent.objects.create",
            side_effect=RuntimeError("Simulated DB crash during outbox insert"),
        ):
            with self.assertRaises(RuntimeError):
                publish_article_with_outbox(draft)

        draft.refresh_from_db()
        self.assertEqual(draft.status, Article.Status.DRAFT)
        self.assertEqual(draft.publication_version, 0)
        self.assertEqual(OutboxEvent.objects.count(), initial_outbox_count)

    def test_follow_and_unfollow_commit_outbox_events_and_exclude_immediately(self):
        # Alice publishes a fanout article while Bob follows her
        Follow.objects.create(follower=self.bob, following=self.alice)
        art = self._create_draft(self.alice, "Published Before Unfollow")
        self.client.force_authenticate(user=self.alice)
        self.client.post(reverse("article-publish", kwargs={"slug": art.slug}))

        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            call_command("dispatch_outbox", stdout=StringIO())

        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=art).count(), 1)

        # Bob unfollows Alice: Follow deleted & OutboxEvent created, FeedEntry cleanup still pending
        self.client.force_authenticate(user=self.bob)
        unfollow_res = self.client.delete(
            reverse("user-follow", kwargs={"username": "alice"})
        )
        self.assertEqual(unfollow_res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(
            OutboxEvent.objects.filter(
                event_type=OutboxEvent.EventType.USER_UNFOLLOWED,
                status=OutboxEvent.Status.PENDING,
            ).count(),
            1,
        )
        # FeedEntry still exists physically before worker runs
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=art).count(), 1)

        # YET following feed immediately excludes Alice's article!
        feed_res = self.client.get(self.following_feed_url)
        self.assertEqual(len(feed_res.data["results"]), 0)

        # Now run dispatcher + worker -> physical FeedEntry row is purged
        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            call_command("dispatch_outbox", stdout=StringIO())
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=art).count(), 0)

        # Bob re-follows Alice -> user.followed outbox event eventually backfills FeedEntry
        follow_res = self.client.post(
            reverse("user-follow", kwargs={"username": "alice"})
        )
        self.assertEqual(follow_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=art).count(), 0)

        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            call_command("dispatch_outbox", stdout=StringIO())
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=art).count(), 1)
        self.assertEqual(len(self.client.get(self.following_feed_url).data["results"]), 1)

    # --- 2. Outbox Dispatcher, Broker Failure, Claim Recovery & Concurrency ---

    def test_dispatcher_publishes_handles_broker_failure_and_recovers_abandoned_claims(self):
        ev1 = OutboxEvent.objects.create(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_type="article",
            aggregate_id="999",
            payload={"article_id": 999, "publication_version": 1},
        )

        # Simulate Redis broker outage during dispatch -> remains pending with retry_count=1
        with patch(
            "articles.tasks.generate_article_feed.apply_async",
            side_effect=RedisConnectionError("Broker unreachable"),
        ):
            res = dispatch_outbox_batch(batch_size=10)
        self.assertEqual(res.claimed, 1)
        self.assertEqual(res.published, 0)
        self.assertEqual(res.failed, 1)

        ev1.refresh_from_db()
        self.assertEqual(ev1.status, OutboxEvent.Status.PENDING)
        self.assertEqual(ev1.retry_count, 1)
        self.assertIn("ConnectionError", ev1.last_error)

        # Simulate abandoned processing claim older than timeout
        abandoned_time = timezone.now() - timedelta(seconds=600)
        OutboxEvent.objects.filter(pk=ev1.pk).update(
            status=OutboxEvent.Status.PROCESSING,
            claimed_at=abandoned_time,
            claim_token=uuid.uuid4(),
        )

        with patch("articles.tasks.generate_article_feed.apply_async") as mock_apply:
            recovered_res = dispatch_outbox_batch(batch_size=10, claim_timeout_seconds=300)
            self.assertEqual(recovered_res.claimed, 1)
            self.assertEqual(recovered_res.published, 1)
            mock_apply.assert_called_once()

        ev1.refresh_from_db()
        self.assertEqual(ev1.status, OutboxEvent.Status.PUBLISHED)
        self.assertIsNotNone(ev1.published_at)

    def test_concurrent_dispatchers_do_not_double_claim_same_event(self):
        for idx in range(3):
            OutboxEvent.objects.create(
                event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
                aggregate_type="article",
                aggregate_id=str(idx + 1),
                payload={"article_id": idx + 1, "publication_version": 1},
            )

        second_conn = connections.create_connection("default")
        try:
            second_conn.set_autocommit(False)
            with second_conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM articles_outboxevent "
                    "WHERE status = 'pending' ORDER BY created_at ASC LIMIT 1 FOR UPDATE"
                )
                locked_row_id = cursor.fetchone()[0]

                _, claimed = claim_outbox_batch(batch_size=10)
                claimed_ids = {ev.id for ev in claimed}
                self.assertNotIn(locked_row_id, claimed_ids)
                self.assertEqual(len(claimed_ids), 2)
            second_conn.rollback()
        finally:
            second_conn.close()

    # --- 3. Idempotency, Retries & Exhaustion Tests ---

    def test_duplicate_task_execution_is_idempotent_via_processed_event(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        art = self._create_draft(self.alice, "Idempotent Delivery Article")
        published = publish_article_with_outbox(art)
        event = OutboxEvent.objects.get(aggregate_id=str(published.id))

        # Execute worker task twice with the same event_id
        r1 = generate_article_feed.apply(
            kwargs={"event_id": str(event.id), "payload": event.payload}
        ).get()
        r2 = generate_article_feed.apply(
            kwargs={"event_id": str(event.id), "payload": event.payload}
        ).get()

        self.assertEqual(r1["status"], "processed")
        self.assertEqual(r2["status"], "duplicate_skipped")
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=published).count(), 1)
        self.assertEqual(
            ProcessedEvent.objects.filter(
                event_id=event.id,
                consumer_name="articles.generate_article_feed",
            ).count(),
            1,
        )

    def test_transient_task_failure_retries_and_rolls_back_processed_event(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        art = self._create_draft(self.alice, "Retry Recovery Article")
        published = publish_article_with_outbox(art)
        event = OutboxEvent.objects.get(aggregate_id=str(published.id))

        # 1st attempt raises transient OperationalError -> Celery raises Retry and
        # transaction.atomic() rolls back ProcessedEvent so retry is not skipped
        with patch.object(
            FeedEntry.objects,
            "bulk_create",
            side_effect=OperationalError("Transient PostgreSQL deadlock"),
        ):
            with self.assertRaises(Retry):
                generate_article_feed.apply(
                    kwargs={"event_id": str(event.id), "payload": event.payload},
                    throw=True,
                )

        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=published).count(), 0)
        self.assertFalse(ProcessedEvent.objects.filter(event_id=event.id).exists())

        # 2nd attempt succeeds cleanly and commits both FeedEntry and ProcessedEvent
        res = generate_article_feed.apply(
            kwargs={"event_id": str(event.id), "payload": event.payload},
            throw=True,
        ).get()
        self.assertEqual(res["status"], "processed")
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=published).count(), 1)
        self.assertTrue(ProcessedEvent.objects.filter(event_id=event.id).exists())

    def test_permanent_failure_marks_outbox_event_failed_and_requeue_recovers(self):
        bad_event = OutboxEvent.objects.create(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_type="article",
            aggregate_id="bad",
            payload={"invalid_key": "missing_article_id"},
        )

        with self.assertRaises(PermanentTaskError):
            generate_article_feed.apply(
                kwargs={"event_id": str(bad_event.id), "payload": bad_event.payload},
                throw=True,
            )

        bad_event.refresh_from_db()
        self.assertEqual(bad_event.status, OutboxEvent.Status.FAILED)
        self.assertIn("PermanentTaskError", bad_event.last_error)
        self.assertFalse(ProcessedEvent.objects.filter(event_id=bad_event.id).exists())

        # Requeue command resets failed event back to pending
        call_command("retry_failed_outbox", event_id=[str(bad_event.id)], stdout=StringIO())
        bad_event.refresh_from_db()
        self.assertEqual(bad_event.status, OutboxEvent.Status.PENDING)
        self.assertEqual(bad_event.retry_count, 0)

    # --- 4. Stale Event & Publication Version Protection Tests ---

    def test_stale_publication_event_after_unpublish_or_republish_cannot_resurrect_entries(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        art = self._create_draft(self.alice, "Versioned Post")

        # Publish v1 -> creates outbox event v1
        self.client.force_authenticate(user=self.alice)
        self.client.post(reverse("article-publish", kwargs={"slug": art.slug}))
        v1_event = OutboxEvent.objects.get(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_id=str(art.id),
        )
        self.assertEqual(v1_event.payload["publication_version"], 1)

        # Immediately unpublish before v1 task runs
        self.client.post(reverse("article-unpublish", kwargs={"slug": art.slug}))
        unpub_event = OutboxEvent.objects.get(
            event_type=OutboxEvent.EventType.ARTICLE_UNPUBLISHED,
            aggregate_id=str(art.id),
        )

        # Out-of-order execution: unpublish runs first, then stale v1 publish arrives
        remove_article_feed.apply(
            kwargs={"event_id": str(unpub_event.id), "payload": unpub_event.payload}
        ).get()
        stale_res = generate_article_feed.apply(
            kwargs={"event_id": str(v1_event.id), "payload": v1_event.payload}
        ).get()

        self.assertEqual(stale_res["status"], "stale_or_hybrid_skipped")
        self.assertEqual(FeedEntry.objects.filter(article=art).count(), 0)

        # Republish as v2, then replay stale unpublish v1 -> must NOT delete v2 entries
        self.client.post(reverse("article-publish", kwargs={"slug": art.slug}))
        v2_event = OutboxEvent.objects.filter(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_id=str(art.id),
        ).order_by("-created_at").first()
        self.assertEqual(v2_event.payload["publication_version"], 2)

        generate_article_feed.apply(
            kwargs={"event_id": str(v2_event.id), "payload": v2_event.payload}
        ).get()
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=art).count(), 1)

        # Stale unpublish with a brand-new event_id carrying version=1 cannot delete v2 entries
        stale_cleanup_res = remove_article_feed.apply(
            kwargs={
                "event_id": str(uuid.uuid4()),
                "payload": {
                    "article_id": art.id,
                    "author_id": self.alice.id,
                    "publication_version": 1,
                },
            }
        ).get()
        self.assertEqual(stale_cleanup_res["status"], "stale_skipped")
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=art).count(), 1)

    @override_settings(FEED_CELEBRITY_THRESHOLD=2)
    def test_hybrid_articles_never_generate_feed_entries_asynchronously(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        Follow.objects.create(follower=self.charlie, following=self.alice)
        art = self._create_draft(self.alice, "Async Celebrity Post")

        self.client.force_authenticate(user=self.alice)
        self.client.post(reverse("article-publish", kwargs={"slug": art.slug}))

        with override_settings(CELERY_TASK_ALWAYS_EAGER=True):
            call_command("dispatch_outbox", stdout=StringIO())

        art.refresh_from_db()
        self.assertEqual(art.feed_distribution, Article.FeedDistribution.HYBRID)
        self.assertEqual(FeedEntry.objects.filter(article=art).count(), 0)

        self.client.force_authenticate(user=self.bob)
        feed_res = self.client.get(self.following_feed_url)
        self.assertEqual([r["slug"] for r in feed_res.data["results"]], [art.slug])