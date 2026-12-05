from django.urls import path

from .views import (
    ArticleBookmarkAPIView,
    ArticleClapAPIView,
    FollowToggleAPIView,
    OwnBookmarksListAPIView,
)

urlpatterns = [
    path(
        "users/<str:username>/follow",
        FollowToggleAPIView.as_view(),
        name="user-follow",
    ),
    path(
        "articles/<slug:slug>/clap",
        ArticleClapAPIView.as_view(),
        name="article-clap",
    ),
    path(
        "articles/<slug:slug>/bookmark",
        ArticleBookmarkAPIView.as_view(),
        name="article-bookmark",
    ),
    path(
        "users/me/bookmarks",
        OwnBookmarksListAPIView.as_view(),
        name="own-bookmarks",
    ),
]