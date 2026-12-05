from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Exists, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from comments.models import Comment
from inkstack.cache import (
    CacheTTL,
    build_article_detail_key,
    build_author_articles_key,
    build_following_feed_key,
    build_global_feed_key,
    build_public_articles_key,
    build_tag_articles_key,
    build_tag_list_key,
    get_or_set_cached_response,
    invalidate_article_caches,
)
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

from articles.services.feed_service import (
    fetch_merged_following_page,
    invalidate_follower_following_feeds_batched,
    publish_article_with_outbox,
    record_article_deleted_outbox,
    unpublish_article_with_outbox,
)
from social.models import Follow

User = get_user_model()


def get_annotated_articles_queryset(*, include_content: bool = False):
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
        cache_key = build_public_articles_key(request.query_params)

        def produce_response() -> dict:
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
            return paginator.get_paginated_response(serializer.data).data

        payload = get_or_set_cached_response(
            cache_key=cache_key,
            timeout=CacheTTL.PUBLIC_ARTICLE_LIST,
            producer=produce_response,
            use_stampede_lock=True,
        )
        return Response(payload, status=status.HTTP_200_OK)

    def post(self, request):
        serializer = ArticleWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # New articles are always Draft; do not invalidate public collection caches.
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
        # Fast path for unauthenticated requests or published articles via cache-aside.
        # Note: Drafts are NEVER stored in cache; if cache misses, _get_article_for_read
        # enforces author visibility and bypasses caching when status == DRAFT.
        cache_key = build_article_detail_key(slug)

        def produce_published_detail() -> dict:
            article = self._get_article_for_read(request, slug)
            if article.status != Article.Status.PUBLISHED:
                # Signal caller not to cache private draft payloads
                raise _PrivateDraftBypass(ArticleDetailSerializer(article).data)
            return ArticleDetailSerializer(article).data

        try:
            payload = get_or_set_cached_response(
                cache_key=cache_key,
                timeout=CacheTTL.ARTICLE_DETAIL,
                producer=produce_published_detail,
                use_stampede_lock=True,
            )
            return Response(payload, status=status.HTTP_200_OK)
        except _PrivateDraftBypass as draft_exc:
            return Response(draft_exc.payload, status=status.HTTP_200_OK)

    def patch(self, request, slug: str):
        article = get_object_or_404(
            Article.objects.select_related("author", "author__profile").prefetch_related("tags"),
            slug=slug,
        )
        self.check_object_permissions(request, article)
        old_tag_slugs = list(article.tags.values_list("slug", flat=True))

        serializer = ArticleWriteSerializer(
            article,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            article = serializer.save()
            is_published = article.status == Article.Status.PUBLISHED
            tag_slugs = sorted(
                set(old_tag_slugs) | set(article.tags.values_list("slug", flat=True))
            )
            author_username = article.author.username
            author_id = article.author_id
            article_slug = article.slug

            def on_patch_commit():
                invalidate_article_caches(
                    slug=article_slug,
                    author_username=author_username,
                    tag_slugs=tag_slugs,
                    follower_ids=None,
                    invalidate_collections=is_published,
                )
                if is_published and Follow.objects.filter(following_id=author_id).count() <= 200:
                    invalidate_follower_following_feeds_batched(author_id)

            transaction.on_commit(on_patch_commit)

        hydrated = get_annotated_articles_queryset(include_content=True).get(pk=article.pk)
        return Response(ArticleDetailSerializer(hydrated).data, status=status.HTTP_200_OK)

    def delete(self, request, slug: str):
        with transaction.atomic():
            article = get_object_or_404(
                Article.objects.select_related("author").prefetch_related("tags"),
                slug=slug,
            )
            self.check_object_permissions(request, article)
            article_id = article.id
            article_slug = article.slug
            author_id = article.author_id
            author_username = article.author.username
            publication_version = article.publication_version
            was_published = article.status == Article.Status.PUBLISHED
            tag_slugs = list(article.tags.values_list("slug", flat=True))

            record_article_deleted_outbox(
                article_id=article_id,
                author_id=author_id,
                publication_version=publication_version,
            )
            article.delete()

            def on_delete_commit():
                invalidate_article_caches(
                    slug=article_slug,
                    author_username=author_username,
                    tag_slugs=tag_slugs,
                    follower_ids=None,
                    invalidate_collections=was_published,
                )
                if was_published and Follow.objects.filter(following_id=author_id).count() <= 200:
                    invalidate_follower_following_feeds_batched(author_id)

            transaction.on_commit(on_delete_commit)
        return Response(status=status.HTTP_204_NO_CONTENT)


class _PrivateDraftBypass(Exception):
    """Internal control-flow signal to return an author's draft without caching it."""

    def __init__(self, payload: dict):
        self.payload = payload
        super().__init__("Bypassing public cache for private draft.")


class ArticlePublishAPIView(APIView):
    permission_classes = [IsAuthenticated, IsArticleAuthor]

    def post(self, request, slug: str):
        article = get_object_or_404(
            Article.objects.select_related("author", "author__profile").prefetch_related("tags"),
            slug=slug,
        )
        self.check_object_permissions(request, article)

        with transaction.atomic():
            published_article = publish_article_with_outbox(article)
            tag_slugs = list(published_article.tags.values_list("slug", flat=True))
            author_username = published_article.author.username
            author_id = published_article.author_id
            article_slug = published_article.slug

            def on_publish_commit():
                invalidate_article_caches(
                    slug=article_slug,
                    author_username=author_username,
                    tag_slugs=tag_slugs,
                    follower_ids=None,
                    invalidate_collections=True,
                )
                if Follow.objects.filter(following_id=author_id).count() <= 200:
                    invalidate_follower_following_feeds_batched(author_id)

            transaction.on_commit(on_publish_commit)

        hydrated = get_annotated_articles_queryset(include_content=True).get(
            pk=published_article.pk
        )
        return Response(ArticleDetailSerializer(hydrated).data, status=status.HTTP_200_OK)


class ArticleUnpublishAPIView(APIView):
    permission_classes = [IsAuthenticated, IsArticleAuthor]

    def post(self, request, slug: str):
        article = get_object_or_404(
            Article.objects.select_related("author", "author__profile").prefetch_related("tags"),
            slug=slug,
        )
        self.check_object_permissions(request, article)

        with transaction.atomic():
            unpublished_article = unpublish_article_with_outbox(article)
            tag_slugs = list(unpublished_article.tags.values_list("slug", flat=True))
            author_username = unpublished_article.author.username
            author_id = unpublished_article.author_id
            article_slug = unpublished_article.slug

            def on_unpublish_commit():
                invalidate_article_caches(
                    slug=article_slug,
                    author_username=author_username,
                    tag_slugs=tag_slugs,
                    follower_ids=None,
                    invalidate_collections=True,
                )
                if Follow.objects.filter(following_id=author_id).count() <= 200:
                    invalidate_follower_following_feeds_batched(author_id)

            transaction.on_commit(on_unpublish_commit)

        hydrated = get_annotated_articles_queryset(include_content=True).get(
            pk=unpublished_article.pk
        )
        return Response(ArticleDetailSerializer(hydrated).data, status=status.HTTP_200_OK)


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
        cache_key = build_author_articles_key(username, request.query_params)

        def produce_response() -> dict:
            author = get_object_or_404(User.objects.only("id", "username"), username=username)
            queryset = (
                get_annotated_articles_queryset(include_content=False)
                .filter(author=author, status=Article.Status.PUBLISHED)
                .order_by("-published_at", "-id")
            )
            paginator = StandardResultsSetPagination()
            page = paginator.paginate_queryset(queryset, request, view=self)
            serializer = ArticleListSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data).data

        payload = get_or_set_cached_response(
            cache_key=cache_key,
            timeout=CacheTTL.AUTHOR_ARTICLE_LIST,
            producer=produce_response,
        )
        return Response(payload, status=status.HTTP_200_OK)


class TagListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        cache_key = build_tag_list_key(request.query_params)

        def produce_response() -> dict:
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
            return paginator.get_paginated_response(serializer.data).data

        payload = get_or_set_cached_response(
            cache_key=cache_key,
            timeout=CacheTTL.TAG_LIST,
            producer=produce_response,
        )
        return Response(payload, status=status.HTTP_200_OK)


class TagArticlesListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug: str):
        cache_key = build_tag_articles_key(slug, request.query_params)

        def produce_response() -> dict:
            tag = get_object_or_404(Tag.objects.only("id", "slug"), slug=slug)
            queryset = (
                get_annotated_articles_queryset(include_content=False)
                .filter(tags=tag, status=Article.Status.PUBLISHED)
                .order_by("-published_at", "-id")
            )
            paginator = StandardResultsSetPagination()
            page = paginator.paginate_queryset(queryset, request, view=self)
            serializer = ArticleListSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data).data

        payload = get_or_set_cached_response(
            cache_key=cache_key,
            timeout=CacheTTL.TAG_ARTICLE_LIST,
            producer=produce_response,
        )
        return Response(payload, status=status.HTTP_200_OK)


class GlobalFeedAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        cache_key = build_global_feed_key(request.query_params)

        def produce_response() -> dict:
            queryset = (
                get_annotated_articles_queryset(include_content=False)
                .filter(status=Article.Status.PUBLISHED)
                .order_by("-published_at", "-id")
            )
            paginator = ArticleCursorPagination()
            page = paginator.paginate_queryset(queryset, request, view=self)
            serializer = ArticleListSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data).data

        payload = get_or_set_cached_response(
            cache_key=cache_key,
            timeout=CacheTTL.GLOBAL_FEED,
            producer=produce_response,
            use_stampede_lock=True,
        )
        return Response(payload, status=status.HTTP_200_OK)


class FollowingFeedAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        cache_key = build_following_feed_key(request.user.id, request.query_params)
        request_path = request.build_absolute_uri(request.path)

        def produce_response() -> dict:
            page_data = fetch_merged_following_page(
                user_id=request.user.id,
                base_articles_queryset=get_annotated_articles_queryset(include_content=False),
                query_params=request.query_params,
                request_path=request_path,
            )
            serializer = ArticleListSerializer(page_data["_ordered_articles"], many=True)
            return {
                "next": page_data["next"],
                "previous": page_data["previous"],
                "results": serializer.data,
            }

        payload = get_or_set_cached_response(
            cache_key=cache_key,
            timeout=CacheTTL.FOLLOWING_FEED,
            producer=produce_response,
        )
        return Response(payload, status=status.HTTP_200_OK)