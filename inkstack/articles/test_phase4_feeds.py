from datetime import timedelta
from io import StringIO
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITransactionTestCase

from account.models import UserProfile
from articles.models import Article, FeedEntry, Tag
from social.models import Follow

User = get_user_model()


class Phase4FeedGenerationTests(APITransactionTestCase):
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

        self.celeb = User.objects.create_user(
            username="celeb", email="celeb@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.celeb)

        self.tag_sys = Tag.objects.create(name="systems", slug="systems")
        self.following_feed_url = reverse("following-feed")
        self.global_feed_url = reverse("global-feed")

    def tearDown(self):
        cache.clear()

    def _drain_outbox(self) -> None:
        with override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True):
            call_command("dispatch_outbox", stdout=StringIO())

    def _create_draft(self, author, title: str) -> Article:
        art = Article.objects.create(
            author=author,
            title=title,
            content=f"Body for {title}",
        )
        art.tags.set([self.tag_sys])
        return art

    def test_fanout_on_publish_creates_entries_for_followers_only_and_is_idempotent(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        Follow.objects.create(follower=self.charlie, following=self.alice)

        draft = self._create_draft(self.alice, "Ordinary Fanout Post")
        self.assertEqual(FeedEntry.objects.filter(article=draft).count(), 0)

        self.client.force_authenticate(user=self.alice)
        publish_url = reverse("article-publish", kwargs={"slug": draft.slug})

        res1 = self.client.post(publish_url)
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        self._drain_outbox()

        draft.refresh_from_db()
        self.assertEqual(draft.feed_distribution, Article.FeedDistribution.FANOUT)
        self.assertEqual(FeedEntry.objects.filter(article=draft).count(), 2)
        self.assertTrue(FeedEntry.objects.filter(user=self.bob, article=draft).exists())
        self.assertTrue(FeedEntry.objects.filter(user=self.charlie, article=draft).exists())
        self.assertFalse(FeedEntry.objects.filter(user=self.alice, article=draft).exists())

        res2 = self.client.post(publish_url)
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(article=draft).count(), 2)

        alice_feed = self.client.get(self.following_feed_url)
        self.assertEqual(len(alice_feed.data["results"]), 0)

    def test_author_with_no_followers_creates_zero_entries(self):
        draft = self._create_draft(self.alice, "Lonely Post")
        self.client.force_authenticate(user=self.alice)
        res = self.client.post(reverse("article-publish", kwargs={"slug": draft.slug}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(article=draft).count(), 0)

    def test_unpublish_and_delete_remove_feed_entries(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        art1 = self._create_draft(self.alice, "To Unpublish")
        art2 = self._create_draft(self.alice, "To Delete")

        self.client.force_authenticate(user=self.alice)
        self.client.post(reverse("article-publish", kwargs={"slug": art1.slug}))
        self.client.post(reverse("article-publish", kwargs={"slug": art2.slug}))
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(user=self.bob).count(), 2)

        unpub_res = self.client.post(reverse("article-unpublish", kwargs={"slug": art1.slug}))
        self.assertEqual(unpub_res.status_code, status.HTTP_200_OK)
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(article=art1).count(), 0)
        self.assertEqual(FeedEntry.objects.filter(user=self.bob).count(), 1)

        del_res = self.client.delete(reverse("article-detail", kwargs={"slug": art2.slug}))
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(article_id=art2.id).count(), 0)

    @override_settings(FEED_CELEBRITY_THRESHOLD=2)
    def test_hybrid_threshold_distribution_republish_and_no_retroactive_reclassification(self):
        Follow.objects.create(follower=self.bob, following=self.celeb)
        Follow.objects.create(follower=self.charlie, following=self.celeb)

        hybrid_art = self._create_draft(self.celeb, "Celebrity Broadcast")
        self.client.force_authenticate(user=self.celeb)
        pub_res = self.client.post(reverse("article-publish", kwargs={"slug": hybrid_art.slug}))
        self.assertEqual(pub_res.status_code, status.HTTP_200_OK)
        self._drain_outbox()

        hybrid_art.refresh_from_db()
        self.assertEqual(hybrid_art.feed_distribution, Article.FeedDistribution.HYBRID)
        self.assertEqual(FeedEntry.objects.filter(article=hybrid_art).count(), 0)

        self.client.force_authenticate(user=self.bob)
        bob_feed = self.client.get(self.following_feed_url)
        self.assertEqual([a["slug"] for a in bob_feed.data["results"]], [hybrid_art.slug])

        # Drop follower count below threshold: existing published article stays HYBRID
        self.client.force_authenticate(user=self.charlie)
        self.client.delete(reverse("user-follow", kwargs={"username": "celeb"}))
        self._drain_outbox()
        hybrid_art.refresh_from_db()
        self.assertEqual(hybrid_art.feed_distribution, Article.FeedDistribution.HYBRID)

        # Unpublishing removes it from Bob's feed
        self.client.force_authenticate(user=self.celeb)
        self.client.post(reverse("article-unpublish", kwargs={"slug": hybrid_art.slug}))
        self._drain_outbox()
        self.client.force_authenticate(user=self.bob)
        self.assertEqual(len(self.client.get(self.following_feed_url).data["results"]), 0)

        # Republishing with 1 follower recalculates strategy to FANOUT
        self.client.force_authenticate(user=self.celeb)
        self.client.post(reverse("article-publish", kwargs={"slug": hybrid_art.slug}))
        self._drain_outbox()
        hybrid_art.refresh_from_db()
        self.assertEqual(hybrid_art.feed_distribution, Article.FeedDistribution.FANOUT)
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=hybrid_art).count(), 1)

    @override_settings(FEED_CELEBRITY_THRESHOLD=2)
    def test_follow_and_unfollow_backfill_and_purge(self):
        alice_art = self._create_draft(self.alice, "Alice Historical Post")
        self.client.force_authenticate(user=self.alice)
        self.client.post(reverse("article-publish", kwargs={"slug": alice_art.slug}))
        self._drain_outbox()
        alice_art.refresh_from_db()
        self.assertEqual(alice_art.feed_distribution, Article.FeedDistribution.FANOUT)

        Follow.objects.create(follower=self.alice, following=self.celeb)
        Follow.objects.create(follower=self.charlie, following=self.celeb)
        celeb_art = self._create_draft(self.celeb, "Celeb Historical Post")
        self.client.force_authenticate(user=self.celeb)
        self.client.post(reverse("article-publish", kwargs={"slug": celeb_art.slug}))
        self._drain_outbox()
        celeb_art.refresh_from_db()
        self.assertEqual(celeb_art.feed_distribution, Article.FeedDistribution.HYBRID)

        self.client.force_authenticate(user=self.bob)
        f1 = self.client.post(reverse("user-follow", kwargs={"username": "alice"}))
        self.assertEqual(f1.status_code, status.HTTP_201_CREATED)
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=alice_art).count(), 1)

        f1_dup = self.client.post(reverse("user-follow", kwargs={"username": "alice"}))
        self.assertEqual(f1_dup.status_code, status.HTTP_200_OK)
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=alice_art).count(), 1)

        f2 = self.client.post(reverse("user-follow", kwargs={"username": "celeb"}))
        self.assertEqual(f2.status_code, status.HTTP_201_CREATED)
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=celeb_art).count(), 0)

        bob_feed = self.client.get(self.following_feed_url)
        slugs = {item["slug"] for item in bob_feed.data["results"]}
        self.assertEqual(slugs, {alice_art.slug, celeb_art.slug})

        uf1 = self.client.delete(reverse("user-follow", kwargs={"username": "alice"}))
        self.assertEqual(uf1.status_code, status.HTTP_204_NO_CONTENT)
        self._drain_outbox()
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=alice_art).count(), 0)

        uf2 = self.client.delete(reverse("user-follow", kwargs={"username": "celeb"}))
        self.assertEqual(uf2.status_code, status.HTTP_204_NO_CONTENT)
        self._drain_outbox()
        self.assertEqual(len(self.client.get(self.following_feed_url).data["results"]), 0)

    @override_settings(FEED_CELEBRITY_THRESHOLD=2)
    def test_merged_feed_ordering_tie_breaking_cursor_pagination_and_validation(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        Follow.objects.create(follower=self.bob, following=self.celeb)
        Follow.objects.create(follower=self.charlie, following=self.celeb)

        self.client.force_authenticate(user=self.alice)
        self._create_draft(self.alice, "Alice Unpublished Draft")

        t0 = timezone.now() - timedelta(minutes=10)
        t_tie = timezone.now() - timedelta(minutes=5)
        t_latest = timezone.now() - timedelta(minutes=1)

        a1 = self._create_draft(self.alice, "Post 1 Oldest Fanout")
        self.client.force_authenticate(user=self.alice)
        self.client.post(reverse("article-publish", kwargs={"slug": a1.slug}))
        self._drain_outbox()
        Article.objects.filter(pk=a1.pk).update(published_at=t0)
        FeedEntry.objects.filter(article=a1).update(published_at=t0)

        a2 = self._create_draft(self.celeb, "Post 2 Tie Hybrid Lower ID")
        self.client.force_authenticate(user=self.celeb)
        self.client.post(reverse("article-publish", kwargs={"slug": a2.slug}))
        self._drain_outbox()
        Article.objects.filter(pk=a2.pk).update(published_at=t_tie)

        a3 = self._create_draft(self.alice, "Post 3 Tie Fanout Higher ID")
        self.client.force_authenticate(user=self.alice)
        self.client.post(reverse("article-publish", kwargs={"slug": a3.slug}))
        self._drain_outbox()
        Article.objects.filter(pk=a3.pk).update(published_at=t_tie)
        FeedEntry.objects.filter(article=a3).update(published_at=t_tie)

        a4 = self._create_draft(self.celeb, "Post 4 Latest Hybrid")
        self.client.force_authenticate(user=self.celeb)
        self.client.post(reverse("article-publish", kwargs={"slug": a4.slug}))
        self._drain_outbox()
        Article.objects.filter(pk=a4.pk).update(published_at=t_latest)

        expected_order = [a4.slug, a3.slug, a2.slug, a1.slug]

        self.client.force_authenticate(user=self.bob)
        page1 = self.client.get(f"{self.following_feed_url}?page_size=2")
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(page1.data["next"])
        page1_slugs = [r["slug"] for r in page1.data["results"]]
        self.assertEqual(page1_slugs, expected_order[:2])

        parsed_next = urlparse(page1.data["next"])
        next_cursor = parse_qs(parsed_next.query)["cursor"][0]
        page2 = self.client.get(f"{self.following_feed_url}?page_size=2&cursor={next_cursor}")
        self.assertEqual(page2.status_code, status.HTTP_200_OK)
        self.assertIsNone(page2.data["next"])
        page2_slugs = [r["slug"] for r in page2.data["results"]]
        self.assertEqual(page2_slugs, expected_order[2:])

        self.assertEqual(page1_slugs + page2_slugs, expected_order)

        bad_cursor_res = self.client.get(f"{self.following_feed_url}?cursor=not-a-valid-cursor!!!")
        self.assertEqual(bad_cursor_res.status_code, status.HTTP_400_BAD_REQUEST)

        oversized_res = self.client.get(f"{self.following_feed_url}?page_size=500")
        self.assertEqual(oversized_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(oversized_res.data["results"]), 4)

        self.client.force_authenticate(user=None)
        global_res = self.client.get(self.global_feed_url)
        self.assertEqual(global_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(global_res.data["results"]), 4)

    def test_backfill_management_command_is_idempotent_and_respects_distribution(self):
        Follow.objects.create(follower=self.bob, following=self.alice)
        Follow.objects.create(follower=self.bob, following=self.celeb)

        fanout_art = Article.objects.create(
            author=self.alice,
            title="Legacy Fanout Article",
            content="Body",
            status=Article.Status.PUBLISHED,
            feed_distribution=Article.FeedDistribution.FANOUT,
            published_at=timezone.now(),
        )
        hybrid_art = Article.objects.create(
            author=self.celeb,
            title="Legacy Hybrid Article",
            content="Body",
            status=Article.Status.PUBLISHED,
            feed_distribution=Article.FeedDistribution.HYBRID,
            published_at=timezone.now(),
        )
        draft_art = Article.objects.create(
            author=self.alice,
            title="Legacy Draft Article",
            content="Body",
            status=Article.Status.DRAFT,
        )

        out = StringIO()
        call_command("backfill_feeds", stdout=out)
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=fanout_art).count(), 1)
        self.assertEqual(FeedEntry.objects.filter(article=hybrid_art).count(), 0)
        self.assertEqual(FeedEntry.objects.filter(article=draft_art).count(), 0)

        call_command("backfill_feeds", stdout=out)
        self.assertEqual(FeedEntry.objects.filter(user=self.bob, article=fanout_art).count(), 1)