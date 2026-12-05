from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


class Tag(models.Model):
    name = models.CharField(max_length=50, unique=True)
    slug = models.SlugField(max_length=60, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class Article(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"

    class FeedDistribution(models.TextChoices):
        FANOUT = "fanout", "Fan-out"
        HYBRID = "hybrid", "Hybrid"

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="articles",
    )
    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=280, unique=True, db_index=True)
    subtitle = models.CharField(max_length=300, blank=True, default="")
    content = models.TextField()
    excerpt = models.CharField(max_length=500, blank=True, default="")
    cover_image = models.URLField(max_length=500, blank=True, default="")
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    feed_distribution = models.CharField(
        max_length=12,
        choices=FeedDistribution.choices,
        default=FeedDistribution.FANOUT,
    )
    tags = models.ManyToManyField(Tag, related_name="articles", blank=True)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-published_at", "-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["status", "-published_at", "-id"],
                name="idx_article_status_pub_id",
            ),
            models.Index(
                fields=["author", "status", "-published_at", "-id"],
                name="idx_article_auth_stat_pub_id",
            ),
            models.Index(
                fields=["author", "status", "feed_distribution", "-published_at", "-id"],
                name="idx_art_auth_dist_pub_id",
            ),
        ]

    @staticmethod
    def generate_unique_slug(title: str, exclude_pk: int | None = None) -> str:
        base_slug = slugify(title)[:240] or "untitled-article"
        candidate = base_slug
        counter = 2
        qs = Article.objects.all()
        if exclude_pk is not None:
            qs = qs.exclude(pk=exclude_pk)
        while qs.filter(slug=candidate).exists():
            suffix = f"-{counter}"
            candidate = f"{base_slug[: 280 - len(suffix)]}{suffix}"
            counter += 1
        return candidate

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self.generate_unique_slug(self.title, exclude_pk=self.pk)
        super().save(*args, **kwargs)

    def publish(self) -> None:
        self.status = self.Status.PUBLISHED
        if self.published_at is None:
            self.published_at = timezone.now()
        self.save(update_fields=["status", "published_at", "updated_at"])

    def unpublish(self) -> None:
        self.status = self.Status.DRAFT
        self.published_at = None
        self.save(update_fields=["status", "published_at", "updated_at"])

    def __str__(self) -> str:
        return self.title


class FeedEntry(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="feed_entries",
    )
    article = models.ForeignKey(
        Article,
        on_delete=models.CASCADE,
        related_name="feed_entries",
    )
    published_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-published_at", "-article_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "article"],
                name="uq_feed_entry_user_article",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "-published_at", "-article"],
                name="idx_feed_user_pub_art",
            ),
        ]

    def __str__(self) -> str:
        return f"FeedEntry(user={self.user_id}, article={self.article_id})"