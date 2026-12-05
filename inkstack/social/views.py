from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Sum, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from articles.models import Article
from articles.serializers import ArticleListSerializer
from articles.services.feed_service import (
    backfill_feed_entries_for_follow,
    remove_feed_entries_for_unfollow,
)
from articles.views import get_annotated_articles_queryset
from inkstack.cache import invalidate_clap_caches, invalidate_follow_caches
from inkstack.pagination import StandardResultsSetPagination

from .models import Bookmark, Clap, Follow
from .serializers import ClapWriteSerializer, FollowSerializer

User = get_user_model()


class FollowToggleAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, username: str):
        target_user = get_object_or_404(User.objects.only("id", "username"), username=username)
        if target_user.id == request.user.id:
            return Response(
                {"detail": "You cannot follow yourself."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            follow_obj, created = Follow.objects.get_or_create(
                follower=request.user,
                following=target_user,
            )
            if created:
                backfill_feed_entries_for_follow(
                    follower_id=request.user.id,
                    author_id=target_user.id,
                )
                follower_id = request.user.id
                follower_username = request.user.username
                following_username = target_user.username
                transaction.on_commit(
                    lambda: invalidate_follow_caches(
                        follower_id=follower_id,
                        follower_username=follower_username,
                        following_username=following_username,
                    )
                )

        serializer = FollowSerializer(follow_obj)
        response_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(serializer.data, status=response_status)

    def delete(self, request, username: str):
        target_user = get_object_or_404(User.objects.only("id", "username"), username=username)
        with transaction.atomic():
            follow_obj = get_object_or_404(
                Follow,
                follower=request.user,
                following=target_user,
            )
            follow_obj.delete()
            remove_feed_entries_for_unfollow(
                follower_id=request.user.id,
                author_id=target_user.id,
            )
            follower_id = request.user.id
            follower_username = request.user.username
            following_username = target_user.username
            transaction.on_commit(
                lambda: invalidate_follow_caches(
                    follower_id=follower_id,
                    follower_username=follower_username,
                    following_username=following_username,
                )
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class ArticleClapAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_published_article(self, slug: str) -> Article:
        return get_object_or_404(
            Article.objects.select_related("author")
            .prefetch_related("tags")
            .only("id", "slug", "status", "author_id", "author__username"),
            slug=slug,
            status=Article.Status.PUBLISHED,
        )

    def _get_total_claps(self, article: Article) -> int:
        result = Clap.objects.filter(article=article).aggregate(
            total=Coalesce(Sum("count"), Value(0))
        )
        return result["total"]

    def post(self, request, slug: str):
        serializer = ClapWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            article = self._get_published_article(slug)
            clap_obj, created = Clap.objects.update_or_create(
                user=request.user,
                article=article,
                defaults={"count": serializer.validated_data["count"]},
            )
            total_claps = self._get_total_claps(article)
            article_slug = article.slug
            author_username = article.author.username
            tag_slugs = list(article.tags.values_list("slug", flat=True))
            transaction.on_commit(
                lambda: invalidate_clap_caches(
                    article_slug=article_slug,
                    author_username=author_username,
                    tag_slugs=tag_slugs,
                )
            )

        response_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(
            {
                "article_slug": article.slug,
                "user_clap_count": clap_obj.count,
                "total_claps": total_claps,
            },
            status=response_status,
        )

    def delete(self, request, slug: str):
        with transaction.atomic():
            article = self._get_published_article(slug)
            clap_obj = get_object_or_404(Clap, user=request.user, article=article)
            clap_obj.delete()
            article_slug = article.slug
            author_username = article.author.username
            tag_slugs = list(article.tags.values_list("slug", flat=True))
            transaction.on_commit(
                lambda: invalidate_clap_caches(
                    article_slug=article_slug,
                    author_username=author_username,
                    tag_slugs=tag_slugs,
                )
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class ArticleBookmarkAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, slug: str):
        article = get_object_or_404(
            Article.objects.only("id", "slug", "status"),
            slug=slug,
            status=Article.Status.PUBLISHED,
        )
        bookmark_obj, created = Bookmark.objects.get_or_create(
            user=request.user,
            article=article,
        )
        response_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(
            {
                "id": bookmark_obj.id,
                "article_slug": article.slug,
                "created_at": bookmark_obj.created_at,
            },
            status=response_status,
        )

    def delete(self, request, slug: str):
        article = get_object_or_404(Article.objects.only("id", "slug"), slug=slug)
        bookmark_obj = get_object_or_404(
            Bookmark,
            user=request.user,
            article=article,
        )
        bookmark_obj.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class OwnBookmarksListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        queryset = (
            get_annotated_articles_queryset(include_content=False)
            .filter(
                bookmarks__user=request.user,
                status=Article.Status.PUBLISHED,
            )
            .order_by("-bookmarks__created_at", "-id")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)