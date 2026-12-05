from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.test import TransactionTestCase
from django.urls import reverse
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework import status
from rest_framework.test import APITransactionTestCase

from account.models import UserProfile
from articles.models import Article, Tag
from comments.models import Comment
from inkstack.cache import (
    bump_generation,
    get_generation,
    global_feed_gen_key,
    normalize_query_params,
)
from social.models import Follow

User = get_user_model()


class Phase3RedisCacheTests(APITransactionTestCase):
    databases = "__all__"

    def setUp(self):
        cache.clear()
        self.alice = User.objects.create_user(
            username="alice", email="alice@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.alice, bio="Initial Alice Bio")

        self.bob = User.objects.create_user(
            username="bob", email="bob@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.bob, bio="Initial Bob Bio")

        self.charlie = User.objects.create_user(
            username="charlie", email="charlie@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.charlie)

        self.django_tag = Tag.objects.create(name="django", slug="django")
        self.python_tag = Tag.objects.create(name="python", slug="python")

        self.article = Article.objects.create(
            author=self.alice,
            title="Redis Cache Aside in Django",
            subtitle="Architecture notes",
            content="Detailed Redis content",
            excerpt="Short excerpt",
        )
        self.article.tags.set([self.django_tag])
        self.article.publish()

    def tearDown(self):
        cache.clear()

    def test_query_param_normalization_determinism(self):
        q1 = normalize_query_params(
            {"tag": "django", "search": "redis", "page_size": "20", "unused": "ignored"},
            ("cursor", "page_size", "tag", "search"),
        )
        q2 = normalize_query_params(
            {"search": "redis", "page_size": "20", "tag": "django", "cursor": ""},
            ("cursor", "page_size", "tag", "search"),
        )
        q3 = normalize_query_params(
            {"tag": "python", "search": "redis", "page_size": "20"},
            ("cursor", "page_size", "tag", "search"),
        )
        self.assertEqual(q1, q2)
        self.assertNotEqual(q1, q3)

    def test_public_endpoints_cache_hit_miss_and_key_isolation(self):
        # 1. Global feed: miss -> hit (0 DB queries)
        global_url = reverse("global-feed")
        res1 = self.client.get(f"{global_url}?page_size=10")
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res1.data["results"]), 1)

        with self.assertNumQueries(0):
            res2 = self.client.get(f"{global_url}?page_size=10")
        self.assertEqual(res2.data, res1.data)

        # Different page_size must miss cache and query DB
        with self.assertNumQueries(2, using="replica"):
            res3 = self.client.get(f"{global_url}?page_size=5")
        self.assertEqual(res3.status_code, status.HTTP_200_OK)

        # 2. Public article listing with distinct tag filters
        articles_url = reverse("article-list-create")
        django_res1 = self.client.get(f"{articles_url}?page_size=20&tag=django")
        self.assertEqual(len(django_res1.data["results"]), 1)
        with self.assertNumQueries(0):
            django_res2 = self.client.get(f"{articles_url}?page_size=20&tag=django")
        self.assertEqual(django_res2.data, django_res1.data)

        python_res = self.client.get(f"{articles_url}?page_size=20&tag=python")
        self.assertEqual(len(python_res.data["results"]), 0)

        # 3. Article detail cache
        detail_url = reverse("article-detail", kwargs={"slug": self.article.slug})
        detail1 = self.client.get(detail_url)
        self.assertEqual(detail1.status_code, status.HTTP_200_OK)
        with self.assertNumQueries(0):
            detail2 = self.client.get(detail_url)
        self.assertEqual(detail2.data, detail1.data)

        # 4. Public profile cache
        profile_url = reverse("public-profile", kwargs={"username": "alice"})
        prof1 = self.client.get(profile_url)
        with self.assertNumQueries(0):
            prof2 = self.client.get(profile_url)
        self.assertEqual(prof2.data, prof1.data)

        # 5. Author article list cache
        author_articles_url = reverse("user-articles", kwargs={"username": "alice"})
        auth_art1 = self.client.get(author_articles_url)
        with self.assertNumQueries(0):
            auth_art2 = self.client.get(author_articles_url)
        self.assertEqual(auth_art2.data, auth_art1.data)

        # 6. Tag list & Tag articles cache
        tags_url = reverse("tag-list")
        tags1 = self.client.get(tags_url)
        with self.assertNumQueries(0):
            tags2 = self.client.get(tags_url)
        self.assertEqual(tags2.data, tags1.data)

        tag_articles_url = reverse("tag-articles", kwargs={"slug": "django"})
        tag_art1 = self.client.get(tag_articles_url)
        with self.assertNumQueries(0):
            tag_art2 = self.client.get(tag_articles_url)
        self.assertEqual(tag_art2.data, tag_art1.data)

        # 7. Public article comments cache
        Comment.objects.create(article=self.article, author=self.bob, content="Great post!")
        comments_url = reverse("article-comments", kwargs={"slug": self.article.slug})
        comm1 = self.client.get(comments_url)
        self.assertEqual(comm1.data["count"], 1)
        with self.assertNumQueries(0):
            comm2 = self.client.get(comments_url)
        self.assertEqual(comm2.data, comm1.data)

    def test_personalized_following_feed_isolation_and_invalidation(self):
        from io import StringIO
        from django.core.management import call_command
        from django.test import override_settings

        article_charlie = Article.objects.create(
            author=self.charlie,
            title="Charlie Systems Post",
            content="Charlie content",
        )
        article_charlie.publish()

        Follow.objects.create(follower=self.bob, following=self.alice)
        call_command("backfill_feeds", stdout=StringIO())
        following_url = reverse("following-feed")

        self.assertEqual(
            self.client.get(following_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Bob's following feed caches Alice's article
        self.client.force_authenticate(user=self.bob)
        bob_res1 = self.client.get(f"{following_url}?page_size=10")
        self.assertEqual(len(bob_res1.data["results"]), 1)
        self.assertEqual(bob_res1.data["results"][0]["author"]["username"], "alice")

        with self.assertNumQueries(0):
            bob_res2 = self.client.get(f"{following_url}?page_size=10")
        self.assertEqual(bob_res2.data, bob_res1.data)

        # Charlie must NOT receive Bob's cached following feed
        self.client.force_authenticate(user=self.charlie)
        charlie_res = self.client.get(f"{following_url}?page_size=10")
        self.assertEqual(len(charlie_res.data["results"]), 0)

        # Bob follows Charlie -> Bob's following feed cache and both profiles invalidate
        self.client.force_authenticate(user=self.bob)
        follow_res = self.client.post(
            reverse("user-follow", kwargs={"username": "charlie"})
        )
        self.assertEqual(follow_res.status_code, status.HTTP_201_CREATED)

        with override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True):
            call_command("dispatch_outbox", stdout=StringIO())

        bob_res_after_follow = self.client.get(f"{following_url}?page_size=10")
        self.assertEqual(len(bob_res_after_follow.data["results"]), 2)

        # Duplicate follow must NOT bump following-feed generation unnecessarily
        gen_before_dup = get_generation(f"gen:feed:following:user:{self.bob.id}")
        dup_follow_res = self.client.post(
            reverse("user-follow", kwargs={"username": "charlie"})
        )
        self.assertEqual(dup_follow_res.status_code, status.HTTP_200_OK)
        gen_after_dup = get_generation(f"gen:feed:following:user:{self.bob.id}")
        self.assertEqual(gen_after_dup, gen_before_dup)

    def test_article_lifecycle_claps_and_comments_cache_invalidation(self):
        global_url = reverse("global-feed")
        detail_url = reverse("article-detail", kwargs={"slug": self.article.slug})
        comments_url = reverse("article-comments", kwargs={"slug": self.article.slug})

        # Warm caches
        self.client.get(global_url)
        initial_detail = self.client.get(detail_url).data
        self.assertEqual(initial_detail["clap_count"], 0)
        self.assertEqual(initial_detail["comment_count"], 0)

        # Clap invalidates detail & list caches
        self.client.force_authenticate(user=self.bob)
        self.client.post(
            reverse("article-clap", kwargs={"slug": self.article.slug}),
            {"count": 7},
            format="json",
        )
        after_clap_detail = self.client.get(detail_url).data
        self.assertEqual(after_clap_detail["clap_count"], 7)

        # Comment creation invalidates comment list and detail comment_count
        comm_res = self.client.post(comments_url, {"content": "First!"}, format="json")
        comment_id = comm_res.data["id"]
        self.assertEqual(self.client.get(detail_url).data["comment_count"], 1)
        self.assertEqual(self.client.get(comments_url).data["count"], 1)

        # Comment update invalidates comment list
        self.client.patch(
            reverse("comment-detail", kwargs={"id": comment_id}),
            {"content": "Edited comment!"},
            format="json",
        )
        self.assertEqual(
            self.client.get(comments_url).data["results"][0]["content"],
            "Edited comment!",
        )

        # Comment deletion updates counts and list
        self.client.delete(reverse("comment-detail", kwargs={"id": comment_id}))
        self.assertEqual(self.client.get(detail_url).data["comment_count"], 0)
        self.assertEqual(self.client.get(comments_url).data["count"], 0)

        # Unpublishing article removes it from cached global feed immediately
        self.client.force_authenticate(user=self.alice)
        self.client.post(reverse("article-unpublish", kwargs={"slug": self.article.slug}))
        self.client.force_authenticate(user=None)
        self.assertEqual(len(self.client.get(global_url).data["results"]), 0)
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)

    def test_profile_update_invalidates_public_profile_cache(self):
        profile_url = reverse("public-profile", kwargs={"username": "alice"})
        self.assertEqual(self.client.get(profile_url).data["bio"], "Initial Alice Bio")

        self.client.force_authenticate(user=self.alice)
        self.client.patch(
            reverse("own-profile"),
            {"bio": "Updated Alice Bio"},
            format="json",
        )

        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(profile_url).data["bio"], "Updated Alice Bio")

    def test_draft_privacy_and_auth_never_cached(self):
        draft = Article.objects.create(
            author=self.alice,
            title="Top Secret Draft",
            content="Confidential draft text",
        )
        draft_url = reverse("article-detail", kwargs={"slug": draft.slug})

        self.client.force_authenticate(user=self.alice)
        author_res = self.client.get(draft_url)
        self.assertEqual(author_res.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(draft_url).status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(user=self.bob)
        self.assertEqual(self.client.get(draft_url).status_code, status.HTTP_404_NOT_FOUND)

    def test_redis_outage_fails_open_to_postgresql(self):
        global_url = reverse("global-feed")
        detail_url = reverse("article-detail", kwargs={"slug": self.article.slug})

        with (
            patch("django.core.cache.cache.get", side_effect=RedisConnectionError("Redis down")),
            patch("django.core.cache.cache.set", side_effect=RedisConnectionError("Redis down")),
            patch("django.core.cache.cache.add", side_effect=RedisConnectionError("Redis down")),
            patch("django.core.cache.cache.delete", side_effect=RedisConnectionError("Redis down")),
            patch("django.core.cache.cache.incr", side_effect=RedisConnectionError("Redis down")),
        ):
            feed_res = self.client.get(global_url)
            self.assertEqual(feed_res.status_code, status.HTTP_200_OK)
            self.assertEqual(len(feed_res.data["results"]), 1)

            detail_res = self.client.get(detail_url)
            self.assertEqual(detail_res.status_code, status.HTTP_200_OK)

            self.client.force_authenticate(user=self.alice)
            unpub_res = self.client.post(
                reverse("article-unpublish", kwargs={"slug": self.article.slug})
            )
            self.assertEqual(unpub_res.status_code, status.HTTP_200_OK)


class Phase3TransactionInvalidationTests(TransactionTestCase):
    databases = "__all__"

    def setUp(self):
        cache.clear()
        self.alice = User.objects.create_user(
            username="alice_tx", email="alicetx@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.alice)

    def tearDown(self):
        cache.clear()

    def test_invalidation_runs_only_after_commit_and_not_on_rollback(self):
        initial_gen = get_generation(global_feed_gen_key())

        try:
            with transaction.atomic():
                transaction.on_commit(lambda: bump_generation(global_feed_gen_key()))
                raise RuntimeError("Simulated database failure")
        except RuntimeError:
            pass

        self.assertEqual(get_generation(global_feed_gen_key()), initial_gen)

        with transaction.atomic():
            transaction.on_commit(lambda: bump_generation(global_feed_gen_key()))

        self.assertEqual(get_generation(global_feed_gen_key()), initial_gen + 1)