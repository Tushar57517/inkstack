from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from account.models import UserProfile
from articles.models import Article
from social.models import Follow

User = get_user_model()


class ArticleAndFeedTests(APITestCase):
    def setUp(self):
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

    def test_global_and_following_feeds_ordering_and_pagination(self):
        charlie = User.objects.create_user(
            username="charlie", email="charlie@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=charlie)

        # Bob follows Alice, does not follow Charlie
        Follow.objects.create(follower=self.bob, following=self.alice)

        a1 = Article.objects.create(author=self.alice, title="Alice Older", content="Body 1")
        a1.publish()
        a2 = Article.objects.create(author=self.alice, title="Alice Newer", content="Body 2")
        a2.publish()
        c1 = Article.objects.create(author=charlie, title="Charlie Post", content="Body 3")
        c1.publish()
        Article.objects.create(author=self.alice, title="Alice Draft", content="Draft body")

        # Global feed: 3 published articles, newest first
        global_res = self.client.get(f"{self.global_feed_url}?page=1&page_size=2")
        self.assertEqual(global_res.status_code, status.HTTP_200_OK)
        self.assertEqual(global_res.data["count"], 3)
        self.assertEqual(len(global_res.data["results"]), 2)
        self.assertEqual(global_res.data["results"][0]["title"], "Charlie Post")

        # Following feed for Bob: only Alice's 2 published articles
        self.client.force_authenticate(user=self.bob)
        following_res = self.client.get(self.following_feed_url)
        self.assertEqual(following_res.status_code, status.HTTP_200_OK)
        self.assertEqual(following_res.data["count"], 2)
        titles = [item["title"] for item in following_res.data["results"]]
        self.assertEqual(titles, ["Alice Newer", "Alice Older"])