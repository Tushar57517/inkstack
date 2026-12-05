from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from articles.models import Article
from inkstack.cache import (
    CacheTTL,
    build_article_comments_key,
    get_or_set_cached_response,
    invalidate_comment_caches,
)
from inkstack.db_routing import PRIMARY_DB, execute_with_replica_fallback
from inkstack.pagination import StandardResultsSetPagination

from .models import Comment
from .permissions import IsCommentAuthor
from .serializers import CommentSerializer


class ArticleCommentsAPIView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated()]
        return [AllowAny()]

    def _get_published_article_for_read(self, slug: str, *, using: str = PRIMARY_DB) -> Article:
        return get_object_or_404(
            Article.objects.using(using).only("id", "slug", "status"),
            slug=slug,
            status=Article.Status.PUBLISHED,
        )

    def _get_published_article_for_write(self, slug: str) -> Article:
        return get_object_or_404(
            Article.objects.using(PRIMARY_DB)
            .select_related("author")
            .prefetch_related("tags")
            .only("id", "slug", "status", "author_id", "author__username"),
            slug=slug,
            status=Article.Status.PUBLISHED,
        )

    def get(self, request, slug: str):
        cache_key = build_article_comments_key(slug, request.query_params)

        def produce_response() -> dict:
            def fetch_public_comments(db: str) -> dict:
                article = self._get_published_article_for_read(slug, using=db)
                queryset = (
                    Comment.objects.using(db)
                    .filter(article_id=article.id)
                    .select_related("author", "author__profile")
                    .only(
                        "id",
                        "article_id",
                        "content",
                        "created_at",
                        "updated_at",
                        "author__id",
                        "author__username",
                        "author__profile__bio",
                        "author__profile__profile_image",
                    )
                    .order_by("created_at", "id")
                )
                paginator = StandardResultsSetPagination()
                page = paginator.paginate_queryset(queryset, request, view=self)
                serializer = CommentSerializer(page, many=True)
                return paginator.get_paginated_response(serializer.data).data

            return execute_with_replica_fallback(
                fetch_public_comments,
                operation="public_article_comments",
            )

        payload = get_or_set_cached_response(
            cache_key=cache_key,
            timeout=CacheTTL.ARTICLE_COMMENTS,
            producer=produce_response,
        )
        return Response(payload, status=status.HTTP_200_OK)

    def post(self, request, slug: str):
        serializer = CommentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            article = self._get_published_article_for_write(slug)
            comment = serializer.save(article=article, author=request.user)
            author_username = article.author.username
            tag_slugs = list(article.tags.values_list("slug", flat=True))
            transaction.on_commit(
                lambda: invalidate_comment_caches(
                    article_slug=article.slug,
                    author_username=author_username,
                    tag_slugs=tag_slugs,
                    count_changed=True,
                )
            )

        hydrated_comment = (
            Comment.objects.using(PRIMARY_DB)
            .select_related("author", "author__profile")
            .get(pk=comment.pk)
        )
        return Response(
            CommentSerializer(hydrated_comment).data,
            status=status.HTTP_201_CREATED,
        )


class CommentDetailAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCommentAuthor]

    def patch(self, request, id: int):
        with transaction.atomic():
            comment = get_object_or_404(
                Comment.objects.using(PRIMARY_DB).select_related(
                    "author", "author__profile", "article"
                ),
                pk=id,
            )
            self.check_object_permissions(request, comment)
            serializer = CommentSerializer(comment, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            article_slug = comment.article.slug
            transaction.on_commit(
                lambda: invalidate_comment_caches(
                    article_slug=article_slug,
                    count_changed=False,
                )
            )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def delete(self, request, id: int):
        with transaction.atomic():
            comment = get_object_or_404(
                Comment.objects.using(PRIMARY_DB)
                .select_related("article", "article__author")
                .prefetch_related("article__tags"),
                pk=id,
            )
            self.check_object_permissions(request, comment)
            article_slug = comment.article.slug
            author_username = comment.article.author.username
            tag_slugs = list(comment.article.tags.values_list("slug", flat=True))
            comment.delete()
            transaction.on_commit(
                lambda: invalidate_comment_caches(
                    article_slug=article_slug,
                    author_username=author_username,
                    tag_slugs=tag_slugs,
                    count_changed=True,
                )
            )
        return Response(status=status.HTTP_204_NO_CONTENT)