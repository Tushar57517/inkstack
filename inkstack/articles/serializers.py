from django.db import transaction
from django.utils.text import slugify
from rest_framework import serializers

from account.serializers import UserSummarySerializer

from .models import Article, Tag


class TagSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = ["id", "name", "slug"]


class ArticleListSerializer(serializers.ModelSerializer):
    author = UserSummarySerializer(read_only=True)
    tags = TagSerializer(many=True, read_only=True)
    clap_count = serializers.IntegerField(read_only=True)
    comment_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Article
        fields = [
            "id",
            "title",
            "slug",
            "subtitle",
            "excerpt",
            "status",
            "author",
            "tags",
            "clap_count",
            "comment_count",
            "published_at",
            "created_at",
            "updated_at",
        ]


class ArticleDetailSerializer(serializers.ModelSerializer):
    author = UserSummarySerializer(read_only=True)
    tags = TagSerializer(many=True, read_only=True)
    clap_count = serializers.IntegerField(read_only=True)
    comment_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Article
        fields = [
            "id",
            "title",
            "slug",
            "subtitle",
            "content",
            "excerpt",
            "status",
            "author",
            "tags",
            "clap_count",
            "comment_count",
            "published_at",
            "created_at",
            "updated_at",
        ]


class ArticleWriteSerializer(serializers.ModelSerializer):
    tags = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=False,
        write_only=True,
    )

    class Meta:
        model = Article
        fields = ["title", "subtitle", "content", "excerpt", "tags"]

    def validate_tags(self, value: list[str]) -> list[str]:
        cleaned = []
        seen = set()
        for raw_tag in value:
            normalized = raw_tag.strip().lower()
            if normalized and normalized not in seen:
                seen.add(normalized)
                cleaned.append(normalized)
        return cleaned

    def _resolve_tags(self, tag_names: list[str]) -> list[Tag]:
        resolved = []
        for name in tag_names:
            tag_slug = slugify(name) or name
            tag, _ = Tag.objects.get_or_create(
                name=name,
                defaults={"slug": tag_slug},
            )
            resolved.append(tag)
        return resolved

    @transaction.atomic
    def create(self, validated_data: dict) -> Article:
        tag_names = validated_data.pop("tags", [])
        article = Article.objects.create(**validated_data)
        if tag_names:
            article.tags.set(self._resolve_tags(tag_names))
        return article

    @transaction.atomic
    def update(self, instance: Article, validated_data: dict) -> Article:
        tag_names = validated_data.pop("tags", None)
        for attr, val in validated_data.items():
            setattr(instance, attr, val)
        # Preserve original published_at when editing an already published article
        instance.save()
        if tag_names is not None:
            instance.tags.set(self._resolve_tags(tag_names))
        return instance