from django.contrib.auth import get_user_model
from django.db.models import Count, Exists, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from comments.models import Comment
from inkstack.pagination import ArticleCursorPagination, StandardResultsSetPagination
from social.models import Clap, Follow

from .models import Article, Tag
from .permissions import IsArticleAuthor
from .serializers import (
    ArticleDetailSerializer,
    ArticleListSerializer,
    ArticleWriteSerializer,
    TagSerializer,
)

User = get_user_model()


def get_annotated_articles_queryset(*, include_content: bool = False):
    """
    Build the optimized Article queryset:
    - select_related("author", "author__profile") prevents N+1 on UserSummarySerializer.
    - prefetch_related("tags") prevents N+1 on TagSerializer.
    - Correlated Subqueries for clap_count and comment_count avoid Cartesian join
      multiplication between claps and comments.
    - Defers `content` on list/feed queries to avoid transferring large Markdown bodies.
    """
    clap_sum_subquery = (
        Clap.objects.filter(article_id=OuterRef("pk"))
        .values("article_id")
        .annotate(total=Sum("count"))
        .values("total")[:1]
    )

    comment_count_subquery = (
        Comment.objects.filter(article_id=OuterRef("pk"))
        .values("article_id")
        .annotate(total=Count("id"))
        .values("total")[:1]
    )

    queryset = (
        Article.objects.select_related("author", "author__profile")
        .prefetch_related("tags")
        .annotate(
            clap_count=Coalesce(
                Subquery(clap_sum_subquery, output_field=IntegerField()),
                Value(0),
            ),
            comment_count=Coalesce(
                Subquery(comment_count_subquery, output_field=IntegerField()),
                Value(0),
            ),
        )
    )

    if not include_content:
        queryset = queryset.defer("content")

    return queryset


class ArticleListCreateAPIView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated()]
        return [AllowAny()]

    def get(self, request):
        queryset = get_annotated_articles_queryset(include_content=False).filter(
            status=Article.Status.PUBLISHED
        )

        tag_param = request.query_params.get("tag")
        if tag_param:
            clean_tag = tag_param.strip()
            queryset = queryset.filter(
                Exists(
                    Tag.objects.filter(
                        articles=OuterRef("pk"),
                    ).filter(
                        Q(slug__iexact=clean_tag) | Q(name__iexact=clean_tag)
                    )
                )
            )

        search_param = request.query_params.get("search")
        if search_param:
            query = search_param.strip()
            queryset = queryset.filter(
                Q(title__icontains=query)
                | Q(subtitle__icontains=query)
                | Q(excerpt__icontains=query)
                | Q(content__icontains=query)
            )

        queryset = queryset.order_by("-published_at", "-id")

        paginator = ArticleCursorPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
        serializer = ArticleWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        article = serializer.save(author=request.user, status=Article.Status.DRAFT)
        annotated_article = get_annotated_articles_queryset(include_content=True).get(
            pk=article.pk
        )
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
        queryset = get_annotated_articles_queryset(include_content=True)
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
        annotated_article = get_annotated_articles_queryset(include_content=True).get(
            pk=article.pk
        )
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
        annotated_article = get_annotated_articles_queryset(include_content=True).get(
            pk=article.pk
        )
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
        annotated_article = get_annotated_articles_queryset(include_content=True).get(
            pk=article.pk
        )
        return Response(
            ArticleDetailSerializer(annotated_article).data,
            status=status.HTTP_200_OK,
        )


class OwnArticlesListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        queryset = (
            get_annotated_articles_queryset(include_content=False)
            .filter(author=request.user)
            .order_by("-updated_at", "-id")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class PublicUserArticlesListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, username: str):
        author = get_object_or_404(User.objects.only("id", "username"), username=username)
        queryset = (
            get_annotated_articles_queryset(include_content=False)
            .filter(author=author, status=Article.Status.PUBLISHED)
            .order_by("-published_at", "-id")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class TagListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        published_tag_articles = Article.objects.filter(
            tags=OuterRef("pk"),
            status=Article.Status.PUBLISHED,
        )
        tags = (
            Tag.objects.filter(Exists(published_tag_articles))
            .only("id", "name", "slug")
            .order_by("name")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(tags, request, view=self)
        serializer = TagSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class TagArticlesListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug: str):
        tag = get_object_or_404(Tag.objects.only("id", "slug"), slug=slug)
        queryset = (
            get_annotated_articles_queryset(include_content=False)
            .filter(tags=tag, status=Article.Status.PUBLISHED)
            .order_by("-published_at", "-id")
        )
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class GlobalFeedAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        queryset = (
            get_annotated_articles_queryset(include_content=False)
            .filter(status=Article.Status.PUBLISHED)
            .order_by("-published_at", "-id")
        )
        paginator = ArticleCursorPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class FollowingFeedAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        following_subquery = Follow.objects.filter(
            follower=request.user,
            following_id=OuterRef("author_id"),
        )
        queryset = (
            get_annotated_articles_queryset(include_content=False)
            .filter(
                status=Article.Status.PUBLISHED,
            )
            .filter(Exists(following_subquery))
            .order_by("-published_at", "-id")
        )
        paginator = ArticleCursorPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = ArticleListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)