from django.conf import settings
from django.db import models


class Comment(models.Model):
    id = models.BigAutoField(primary_key=True)
    article = models.ForeignKey(
        "articles.Article",
        on_delete=models.CASCADE,
        related_name="comments",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comments",
    )
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(
                fields=["article", "created_at", "id"],
                name="idx_comment_article_created_id",
            ),
        ]

    def __str__(self) -> str:
        return f"Comment({self.id}) by {self.author} on {self.article_id}"