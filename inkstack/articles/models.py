import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


class Tag(models.Model):
    id = models.BigAutoField(primary_key=True)
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=120, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def save(self, *args, **kwargs):
        self.name = self.name.strip().lower()
        if not self.slug:
            base_slug = slugify(self.name) or f"tag-{uuid.uuid4().hex[:8]}"
            self.slug = base_slug
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class Article(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"

    id = models.BigAutoField(primary_key=True)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="articles",
    )
    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=280, unique=True)
    subtitle = models.CharField(max_length=255, blank=True, default="")
    content = models.TextField()
    excerpt = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    tags = models.ManyToManyField(Tag, related_name="articles", blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-published_at", "-id"]
        indexes = [
            models.Index(
                fields=["status", "-published_at", "-id"],
                name="idx_article_status_pub_id",
            ),
            models.Index(
                fields=["author", "status", "-published_at", "-id"],
                name="idx_article_auth_stat_pub_id",
            ),
        ]

    def _generate_unique_slug(self) -> str:
        base_slug = slugify(self.title)[:240] or f"article-{uuid.uuid4().hex[:8]}"
        candidate = base_slug
        counter = 1
        while Article.objects.filter(slug=candidate).exclude(pk=self.pk).exists():
            candidate = f"{base_slug}-{counter}"
            counter += 1
        return candidate

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self._generate_unique_slug()
        super().save(*args, **kwargs)

    def publish(self) -> None:
        if self.status != self.Status.PUBLISHED:
            self.status = self.Status.PUBLISHED
            if self.published_at is None:
                self.published_at = timezone.now()
            self.save(update_fields=["status", "published_at", "updated_at"])

    def unpublish(self) -> None:
        if self.status != self.Status.DRAFT or self.published_at is not None:
            self.status = self.Status.DRAFT
            self.published_at = None
            self.save(update_fields=["status", "published_at", "updated_at"])

    def __str__(self) -> str:
        return f"{self.title} ({self.status})"