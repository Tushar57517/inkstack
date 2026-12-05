from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITransactionTestCase

from account.models import UserProfile
from articles.models import Article
from comments.models import Comment

User = get_user_model()


class CommentTests(APITransactionTestCase):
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

        self.published_article = Article.objects.create(
            author=self.alice, title="Published Post", content="Body"
        )
        self.published_article.publish()

        self.draft_article = Article.objects.create(
            author=self.alice, title="Draft Post", content="Secret draft"
        )

    def test_comment_creation_permissions_and_lifecycle(self):
        pub_comments_url = reverse(
            "article-comments", kwargs={"slug": self.published_article.slug}
        )
        draft_comments_url = reverse(
            "article-comments", kwargs={"slug": self.draft_article.slug}
        )

        self.client.force_authenticate(user=self.bob)

        # Cannot comment on draft
        draft_res = self.client.post(
            draft_comments_url, {"content": "Trying to comment on draft"}, format="json"
        )
        self.assertEqual(draft_res.status_code, status.HTTP_404_NOT_FOUND)

        # Can comment on published article
        create_res = self.client.post(
            pub_comments_url, {"content": "Excellent explanation!"}, format="json"
        )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        comment_id = create_res.data["id"]
        comment_detail_url = reverse("comment-detail", kwargs={"id": comment_id})

        # Another user (Alice) cannot edit Bob's comment
        self.client.force_authenticate(user=self.alice)
        forbidden_edit = self.client.patch(
            comment_detail_url, {"content": "Tampered"}, format="json"
        )
        self.assertEqual(forbidden_edit.status_code, status.HTTP_403_FORBIDDEN)

        # Author (Bob) can edit and delete his comment
        self.client.force_authenticate(user=self.bob)
        edit_res = self.client.patch(
            comment_detail_url, {"content": "Updated explanation!"}, format="json"
        )
        self.assertEqual(edit_res.status_code, status.HTTP_200_OK)
        self.assertEqual(edit_res.data["content"], "Updated explanation!")

        del_res = self.client.delete(comment_detail_url)
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Comment.objects.filter(pk=comment_id).exists())

    def test_comments_list_retains_page_number_pagination_and_avoids_n_plus_one(self):
        for idx in range(4):
            Comment.objects.create(
                article=self.published_article,
                author=self.bob if idx % 2 == 0 else self.alice,
                content=f"Comment {idx}",
            )

        pub_comments_url = reverse(
            "article-comments", kwargs={"slug": self.published_article.slug}
        )

        cache.clear()
        # 1 query for article lookup, 1 query for count, 1 query for comments + author + profile
        with self.assertNumQueries(3, using="replica"):
            res = self.client.get(f"{pub_comments_url}?page=1&page_size=2")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 4)
        self.assertEqual(len(res.data["results"]), 2)
        self.assertIsNotNone(res.data["next"])

        comment_index_names = {idx.name for idx in Comment._meta.indexes}
        self.assertIn("idx_comment_article_created_id", comment_index_names)