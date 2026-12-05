from django.urls import path

from .views import ArticleCommentsAPIView, CommentDetailAPIView

urlpatterns = [
    path(
        "articles/<slug:slug>/comments",
        ArticleCommentsAPIView.as_view(),
        name="article-comments",
    ),
    path(
        "comments/<int:id>",
        CommentDetailAPIView.as_view(),
        name="comment-detail",
    ),
]