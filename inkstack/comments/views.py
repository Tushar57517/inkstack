from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from articles.models import Article
from inkstack.pagination import StandardResultsSetPagination

from .models import Comment
from .permissions import IsCommentAuthor
from .serializers import CommentSerializer


class ArticleCommentsAPIView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated()]
        return [AllowAny()]

    def _get_published_article(self, slug: str) -> Article:
        return get_object_or_404(
            Article.objects.only("id", "slug", "status"),
            slug=slug,
            status=Article.Status.PUBLISHED,
        )

    def get(self, request, slug: str):
        article = self._get_published_article(slug)
        queryset = (
            Comment.objects.filter(article=article)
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
        return paginator.get_paginated_response(serializer.data)

    def post(self, request, slug: str):
        article = self._get_published_article(slug)
        serializer = CommentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment = serializer.save(article=article, author=request.user)
        hydrated_comment = Comment.objects.select_related(
            "author", "author__profile"
        ).get(pk=comment.pk)
        return Response(
            CommentSerializer(hydrated_comment).data,
            status=status.HTTP_201_CREATED,
        )


class CommentDetailAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCommentAuthor]

    def patch(self, request, id: int):
        comment = get_object_or_404(
            Comment.objects.select_related("author", "author__profile"),
            pk=id,
        )
        self.check_object_permissions(request, comment)
        serializer = CommentSerializer(comment, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)

    def delete(self, request, id: int):
        comment = get_object_or_404(Comment, pk=id)
        self.check_object_permissions(request, comment)
        comment.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)