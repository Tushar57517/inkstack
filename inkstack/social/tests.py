from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from account.models import UserProfile
from articles.models import Article
from social.models import Bookmark, Clap, Follow

User = get_user_model()


class SocialInteractionTests(APITestCase):
    def setUp(self):
        self.alice = User.objects.create_user(
            username="alice", email="alice@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.alice)

        self.bob = User.objects.create_user(
            username="bob", email="bob@example.com", password="StrongPassword123!"
        )
        UserProfile.objects.create(user=self.bob)

        self.article = Article.objects.create(
            author=self.alice,
            title="Published Social Target",
            content="Body content",
        )
        self.article.publish()

    def test_follow_self_follow_idempotency_and_unfollow(self):
        self.client.force_authenticate(user=self.bob)

        # Self-follow rejected
        self_follow_url = reverse("user-follow", kwargs={"username": "bob"})
        self.assertEqual(
            self.client.post(self_follow_url).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Follow Alice twice -> single database row
        follow_alice_url = reverse("user-follow", kwargs={"username": "alice"})
        res1 = self.client.post(follow_alice_url)
        res2 = self.client.post(follow_alice_url)
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(Follow.objects.filter(follower=self.bob, following=self.alice).count(), 1)

        # Unfollow Alice
        del_res = self.client.delete(follow_alice_url)
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Follow.objects.count(), 0)

    def test_claps_creation_update_and_range_validation(self):
        self.client.force_authenticate(user=self.bob)
        clap_url = reverse("article-clap", kwargs={"slug": self.article.slug})

        # Out-of-range rejected
        self.assertEqual(
            self.client.post(clap_url, {"count": 0}, format="json").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.post(clap_url, {"count": 51}, format="json").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Create clap
        res1 = self.client.post(clap_url, {"count": 10}, format="json")
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res1.data["user_clap_count"], 10)
        self.assertEqual(res1.data["total_claps"], 10)

        # Update existing clap
        res2 = self.client.post(clap_url, {"count": 25}, format="json")
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(res2.data["user_clap_count"], 25)
        self.assertEqual(res2.data["total_claps"], 25)
        self.assertEqual(Clap.objects.filter(user=self.bob, article=self.article).count(), 1)

    def test_bookmarks_idempotency_deletion_and_page_number_pagination(self):
        self.client.force_authenticate(user=self.bob)
        bookmark_url = reverse("article-bookmark", kwargs={"slug": self.article.slug})
        list_url = reverse("own-bookmarks")

        res1 = self.client.post(bookmark_url)
        res2 = self.client.post(bookmark_url)
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(Bookmark.objects.filter(user=self.bob, article=self.article).count(), 1)

        list_res = self.client.get(f"{list_url}?page=1&page_size=10")
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual(list_res.data["count"], 1)

        del_res = self.client.delete(bookmark_url)
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Bookmark.objects.count(), 0)

    def test_follow_index_registered(self):
        follow_index_names = {idx.name for idx in Follow._meta.indexes}
        self.assertIn("idx_follow_following_created", follow_index_names)