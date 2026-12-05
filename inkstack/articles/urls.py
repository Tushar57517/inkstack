from django.urls import path

from .views import (
    ArticleDetailAPIView,
    ArticleListCreateAPIView,
    ArticlePublishAPIView,
    ArticleUnpublishAPIView,
    FollowingFeedAPIView,
    GlobalFeedAPIView,
    OwnArticlesListAPIView,
    PublicUserArticlesListAPIView,
    TagArticlesListAPIView,
    TagListAPIView,
)

urlpatterns = [
    path("articles", ArticleListCreateAPIView.as_view(), name="article-list-create"),
    path("articles/<slug:slug>", ArticleDetailAPIView.as_view(), name="article-detail"),
    path(
        "articles/<slug:slug>/publish",
        ArticlePublishAPIView.as_view(),
        name="article-publish",
    ),
    path(
        "articles/<slug:slug>/unpublish",
        ArticleUnpublishAPIView.as_view(),
        name="article-unpublish",
    ),
    path("users/me/articles", OwnArticlesListAPIView.as_view(), name="own-articles"),
    path(
        "users/<str:username>/articles",
        PublicUserArticlesListAPIView.as_view(),
        name="user-articles",
    ),
    path("tags", TagListAPIView.as_view(), name="tag-list"),
    path("tags/<slug:slug>/articles", TagArticlesListAPIView.as_view(), name="tag-articles"),
    path("feed/global", GlobalFeedAPIView.as_view(), name="global-feed"),
    path("feed/following", FollowingFeedAPIView.as_view(), name="following-feed"),
]