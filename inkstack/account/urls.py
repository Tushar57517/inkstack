from django.urls import path

from .views import (
    OwnProfileAPIView,
    PublicProfileAPIView,
    UserFollowersListAPIView,
    UserFollowingListAPIView,
    UserRegistrationAPIView,
)

urlpatterns = [
    path("auth/users", UserRegistrationAPIView.as_view(), name="user-register"),
    path("users/me", OwnProfileAPIView.as_view(), name="own-profile"),
    path("users/<str:username>", PublicProfileAPIView.as_view(), name="public-profile"),
    path(
        "users/<str:username>/followers",
        UserFollowersListAPIView.as_view(),
        name="user-followers",
    ),
    path(
        "users/<str:username>/following",
        UserFollowingListAPIView.as_view(),
        name="user-following",
    ),
]