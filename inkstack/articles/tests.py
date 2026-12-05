from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITransactionTestCase

from account.models import UserProfile
from articles.models import Article, Tag
from comments.models import Comment
from social.models import Clap, Follow

User = get_user_model()


class ArticleAndFeedTests(APITransactionTestCase):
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

        self.articles_url = reverse("article-list-create")
        self.global_feed_url = reverse("global-feed")
        self.following_feed_url = reverse("following-feed")

    def test_draft_creation_privacy_and_unique_slugs(self):
        self.client.force_authenticate(user=self.alice)
        payload = {
            "title": "Understanding Django ORM",
            "subtitle": "A practical introduction",
            "content": "Article content goes here...",
            "excerpt": "A short introduction",
            "tags": ["django", "python"],
        }

        res1 = self.client.post(self.articles_url, payload, format="json")
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res1.data["status"], Article.Status.DRAFT)
        slug1 = res1.data["slug"]

        # Create second article with identical title to verify unique slug collision handling
        res2 = self.client.post(self.articles_url, payload, format="json")
        self.assertEqual(res2.status_code, status.HTTP_201_CREATED)
        self.assertNotEqual(slug1, res2.data["slug"])

        # Drafts are hidden from unauthenticated users and other users (404)
        self.client.force_authenticate(user=None)
        detail_url = reverse("article-detail", kwargs={"slug": slug1})
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(len(self.client.get(self.global_feed_url).data["results"]), 0)

        self.client.force_authenticate(user=self.bob)
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)

    def test_ownership_publish_and_unpublish_lifecycle(self):
        self.client.force_authenticate(user=self.alice)
        create_res = self.client.post(
            self.articles_url,
            {"title": "Lifecycle Post", "content": "Initial body"},
            format="json",
        )
        slug = create_res.data["slug"]
        detail_url = reverse("article-detail", kwargs={"slug": slug})
        publish_url = reverse("article-publish", kwargs={"slug": slug})
        unpublish_url = reverse("article-unpublish", kwargs={"slug": slug})

        # Non-owner cannot update
        self.client.force_authenticate(user=self.bob)
        patch_forbidden = self.client.patch(
            detail_url, {"title": "Hacked Title"}, format="json"
        )
        self.assertEqual(patch_forbidden.status_code, status.HTTP_403_FORBIDDEN)

        # Owner can update and publish
        self.client.force_authenticate(user=self.alice)
        patch_ok = self.client.patch(
            detail_url, {"title": "Updated Lifecycle Post"}, format="json"
        )
        self.assertEqual(patch_ok.status_code, status.HTTP_200_OK)

        pub_res = self.client.post(publish_url)
        self.assertEqual(pub_res.status_code, status.HTTP_200_OK)
        self.assertEqual(pub_res.data["status"], Article.Status.PUBLISHED)
        original_published_at = pub_res.data["published_at"]
        self.assertIsNotNone(original_published_at)

        # Editing a published article preserves published_at
        edit_pub_res = self.client.patch(
            detail_url, {"subtitle": "Added subtitle"}, format="json"
        )
        self.assertEqual(edit_pub_res.data["published_at"], original_published_at)

        # Public user can now read it and see it in global feed
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)
        self.assertEqual(len(self.client.get(self.global_feed_url).data["results"]), 1)

        # Owner unpublishes -> becomes private again
        self.client.force_authenticate(user=self.alice)
        unpub_res = self.client.post(unpublish_url)
        self.assertEqual(unpub_res.status_code, status.HTTP_200_OK)
        self.assertEqual(unpub_res.data["status"], Article.Status.DRAFT)
        self.assertIsNone(unpub_res.data["published_at"])

        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(len(self.client.get(self.global_feed_url).data["results"]), 0)

    def test_global_and_following_feeds_cursor_ordering_and_pagination(self):
        charlie = User.objects.create_user(
            username="charlie", email="charlie@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=charlie)

        from io import StringIO
        from django.core.management import call_command

        Follow.objects.create(follower=self.bob, following=self.alice)

        a1 = Article.objects.create(author=self.alice, title="Alice Older", content="Body 1")
        a1.publish()
        a2 = Article.objects.create(author=self.alice, title="Alice Newer", content="Body 2")
        a2.publish()
        c1 = Article.objects.create(author=charlie, title="Charlie Post", content="Body 3")
        c1.publish()
        Article.objects.create(author=self.alice, title="Alice Draft", content="Draft body")

        call_command("backfill_feeds", stdout=StringIO())

        # Global feed uses cursor pagination (no 'count' key; has 'next', 'previous', 'results')
        global_res = self.client.get(f"{self.global_feed_url}?page_size=2")
        self.assertEqual(global_res.status_code, status.HTTP_200_OK)
        self.assertNotIn("count", global_res.data)
        self.assertIn("next", global_res.data)
        self.assertIn("previous", global_res.data)
        self.assertEqual(len(global_res.data["results"]), 2)
        self.assertEqual(global_res.data["results"][0]["title"], "Charlie Post")
        self.assertEqual(global_res.data["results"][1]["title"], "Alice Newer")

        # Follow next cursor link to get the remaining published article
        next_res = self.client.get(global_res.data["next"])
        self.assertEqual(next_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(next_res.data["results"]), 1)
        self.assertEqual(next_res.data["results"][0]["title"], "Alice Older")
        self.assertIsNone(next_res.data["next"])

        # Following feed requires authentication
        self.assertEqual(
            self.client.get(self.following_feed_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Following feed for Bob: only Alice's 2 published articles
        self.client.force_authenticate(user=self.bob)
        following_res = self.client.get(f"{self.following_feed_url}?page_size=1")
        self.assertEqual(following_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(following_res.data["results"]), 1)
        self.assertEqual(following_res.data["results"][0]["title"], "Alice Newer")

        following_page_2 = self.client.get(following_res.data["next"])
        self.assertEqual(following_page_2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(following_page_2.data["results"]), 1)
        self.assertEqual(following_page_2.data["results"][0]["title"], "Alice Older")
        self.assertIsNone(following_page_2.data["next"])

    def test_public_articles_cursor_pagination_filters_and_duplicate_timestamps(self):
        django_tag = Tag.objects.create(name="django", slug="django")
        python_tag = Tag.objects.create(name="python", slug="python")

        shared_timestamp = timezone.now() - timedelta(minutes=10)
        created_articles = []
        for idx in range(5):
            art = Article.objects.create(
                author=self.alice,
                title=f"Python Guide {idx}",
                content="Detailed guide content",
                status=Article.Status.PUBLISHED,
                published_at=shared_timestamp,
            )
            art.tags.add(django_tag)
            if idx % 2 == 0:
                art.tags.add(python_tag)
            created_articles.append(art)

        # Draft must never appear
        draft = Article.objects.create(
            author=self.alice,
            title="Python Secret Draft",
            content="Unpublished",
        )
        draft.tags.add(django_tag)

        # Paginate with identical published_at timestamps: verify -id tie-breaker prevents skips/duplicates
        seen_ids = []
        url = f"{self.articles_url}?page_size=2&tag=django&search=Python"
        while url:
            res = self.client.get(url)
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            for item in res.data["results"]:
                seen_ids.append(item["id"])
            url = res.data["next"]

        expected_ids = [art.id for art in reversed(created_articles)]
        self.assertEqual(seen_ids, expected_ids)

    def test_cursor_pagination_default_and_max_page_size_bounds(self):
        base_time = timezone.now() - timedelta(hours=2)
        for idx in range(55):
            Article.objects.create(
                author=self.alice,
                title=f"Bulk Article {idx}",
                content="Body",
                status=Article.Status.PUBLISHED,
                published_at=base_time + timedelta(seconds=idx),
            )

        # Default page_size is 20
        default_res = self.client.get(self.articles_url)
        self.assertEqual(default_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(default_res.data["results"]), 20)

        # page_size above 50 is capped at 50
        capped_res = self.client.get(f"{self.articles_url}?page_size=100")
        self.assertEqual(capped_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(capped_res.data["results"]), 50)

    def test_database_aggregation_avoids_join_multiplication_and_n_plus_one(self):
        django_tag = Tag.objects.create(name="django", slug="django")
        orm_tag = Tag.objects.create(name="orm", slug="orm")

        for idx in range(3):
            art = Article.objects.create(
                author=self.alice,
                title=f"Annotated Article {idx}",
                content="Full markdown body",
            )
            art.publish()
            art.tags.set([django_tag, orm_tag])

            # 1 clap record of count=12 + 4 comments -> must NOT inflate claps to 12 * 4 = 48
            Clap.objects.create(user=self.bob, article=art, count=12)
            for c_idx in range(4):
                Comment.objects.create(
                    article=art,
                    author=self.bob,
                    content=f"Comment {c_idx}",
                )

        cache.clear()
        # Constant query count regardless of number of articles:
        # 1 query for articles + author + profile + scalar subqueries, 1 query for prefetch tags
        with self.assertNumQueries(2, using="replica"):
            res = self.client.get(self.global_feed_url)

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data["results"]), 3)
        for item in res.data["results"]:
            self.assertEqual(item["clap_count"], 12)
            self.assertEqual(item["comment_count"], 4)
            self.assertEqual(len(item["tags"]), 2)
            self.assertEqual(item["author"]["username"], "alice")

    def test_phase2_indexes_registered_on_models(self):
        article_index_names = {idx.name for idx in Article._meta.indexes}
        self.assertIn("idx_article_status_pub_id", article_index_names)
        self.assertIn("idx_article_auth_stat_pub_id", article_index_names)