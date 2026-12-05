from django.contrib.auth import get_user_model
from django.db.models import Count, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from inkstack.pagination import StandardResultsSetPagination

from .models import Article, Tag
from .permissions import IsArticleAuthor
from .serializers import (
    ArticleDetailSerializer,
    ArticleListSerializer,
    ArticleWriteSerializer,
    TagSerializer,
)

User = get_user_model()


def get_annotated_articles_queryset():
    return (
        Article.objects.select_related("author", "author__profile")
        .prefetch_related("tags")
        .annotate(
            clap_count=Coalesce(Sum("claps__count"), Value(0)),
            comment_count=Count("comments", distinct=True),
        )
    )


class ArticleListCreateAPIView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated()]
        return [AllowAny()]

    def get(self, request):
        queryset = get_annotated_articles_queryset().filter(
            status=Article.Status.PUBLISHED
        )

        tag_param = request.query_params.get("tag")
        if tag_param:
            queryset = queryset.filter(
                Q(tags__slug__iexact=tag_param.strip())
                | Q(tags__name__iexact=tag_param.strip())
            ).distinct()

        search_param = request.query_params.get("search")
        if search_param:
            query = search_param.strip()
            queryset = queryset.filter(
                Q(title__icontains=query)
                | Q(subtitle__icontains=query)
                | Q(excerpt__icontains=query)
                | Q(content__icontains=query)
            )

        queryset = queryset.order_by("-published_at", "-created_at")

        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
        serializer = ArticleWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        article = serializer.save(author=request.user, status=Article.Status.DRAFT)
        annotated_article = get_annotated_articles_queryset().get(pk=article.pk)
        return Response(
            ArticleDetailSerializer(annotated_article).data,
            status=status.HTTP_201_CREATED,
        )


class ArticleDetailAPIView(APIView):
    def get_permissions(self):
        if self.request.method in ("PATCH", "DELETE"):
            return [IsAuthenticated(), IsArticleAuthor()]
        return [AllowAny()]

    def _get_article_for_read(self, request, slug: str) -> Article:
        queryset = get_annotated_articles_queryset()
        if request.user.is_authenticated:
            article = queryset.filter(
                Q(slug=slug) & (Q(status=Article.Status.PUBLISHED) | Q(author=request.user))
            ).first()
        else:
            article = queryset.filter(
                slug=slug,
                status=Article.Status.PUBLISHED,
            ).first()

        if article is None:
            # Return 404 rather than leaking draft existence to unauthorized users
            raise Http404("Article not found.")
        return article

    def get(self, request, slug: str):
        article = self._get_article_for_read(request, slug)
        serializer = ArticleDetailSerializer(article)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def patch(self, request, slug: str):
        article = get_object_or_404(Article, slug=slug)
        self.check_object_permissions(request, article)
        serializer = ArticleWriteSerializer(article, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        annotated_article = get_annotated_articles_queryset().get(pk=article.pk)
        return Response(
            ArticleDetailSerializer(annotated_article).data,
            status=status.HTTP_200_OK,
        )

    def delete(self, request, slug: str):
        article = get_object_or_404(Article, slug=slug)
        self.check_object_permissions(request, article)
        article.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ArticlePublishAPIView(APIView):
    permission_classes = [IsAuthenticated, IsArticleAuthor]

    def post(self, request, slug: str):
        article = get_object_or_404(Article, slug=slug)
        self.check_object_permissions(request, article)
        article.publish()
        annotated_article = get_annotated_articles_queryset().get(pk=article.pk)
        return Response(
            ArticleDetailSerializer(annotated_article).data,
            status=status.HTTP_200_OK,
        )


class ArticleUnpublishAPIView(APIView):
    permission_classes = [IsAuthenticated, IsArticleAuthor]

    def post(self, request, slug: str):
        article = get_object_or_404(Article, slug=slug)
        self.check_object_permissions(request, article)
        article.unpublish()
        annotated_article = get_annotated_articles_queryset().get(pk=article.pk)
        return Response(
            ArticleDetailSerializer(annotated_article).data,
            status=status.HTTP_200_OK,
        )


class OwnArticlesListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        queryset = (
            get_annotated_articles_queryset()
            .filter(author=request.user)
            .order_by("-updated_at", "-created_at")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class PublicUserArticlesListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, username: str):
        author = get_object_or_404(User, username=username)
        queryset = (
            get_annotated_articles_queryset()
            .filter(author=author, status=Article.Status.PUBLISHED)
            .order_by("-published_at", "-created_at")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class TagListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        tags = Tag.objects.filter(
            articles__status=Article.Status.PUBLISHED
        ).distinct().order_by("name")
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(tags, request, view=self)
        serializer = TagSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class TagArticlesListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug: str):
        tag = get_object_or_404(Tag, slug=slug)
        queryset = (
            get_annotated_articles_queryset()
            .filter(tags=tag, status=Article.Status.PUBLISHED)
            .order_by("-published_at", "-created_at")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class GlobalFeedAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        queryset = (
            get_annotated_articles_queryset()
            .filter(status=Article.Status.PUBLISHED)
            .order_by("-published_at", "-created_at")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class FollowingFeedAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        followed_user_ids = request.user.follower_relations.values_list(
            "following_id", flat=True
        )
        queryset = (
            get_annotated_articles_queryset()
            .filter(
                status=Article.Status.PUBLISHED,
                author_id__in=followed_user_ids,
            )
            .order_by("-published_at", "-created_at")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)