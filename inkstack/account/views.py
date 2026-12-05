from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, IntegerField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from inkstack.cache import (
    CacheTTL,
    build_public_profile_key,
    get_or_set_cached_response,
    invalidate_profile_cache,
)
from inkstack.db_routing import PRIMARY_DB, execute_with_replica_fallback
from inkstack.pagination import StandardResultsSetPagination
from social.models import Follow

from .models import UserProfile
from .serializers import (
    OwnProfileSerializer,
    PublicProfileSerializer,
    UserRegistrationSerializer,
    UserSummarySerializer,
)

User = get_user_model()


class UserRegistrationAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = UserRegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(
            {
                "id": user.id,
                "username": user.username,
                "email": user.email,
            },
            status=status.HTTP_201_CREATED,
        )


class OwnProfileAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get_profile(self, user):
        profile, _ = (
            UserProfile.objects.using(PRIMARY_DB)
            .select_related("user")
            .get_or_create(user=user)
        )
        return profile

    def get(self, request):
        profile = self.get_profile(request.user)
        serializer = OwnProfileSerializer(profile)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def patch(self, request):
        with transaction.atomic():
            profile = self.get_profile(request.user)
            serializer = OwnProfileSerializer(profile, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            username = request.user.username
            transaction.on_commit(lambda: invalidate_profile_cache(username))
        return Response(serializer.data, status=status.HTTP_200_OK)


class PublicProfileAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, username: str):
        cache_key = build_public_profile_key(username)

        def produce_response() -> dict:
            def fetch_public_profile(db: str) -> dict:
                followers_subquery = (
                    Follow.objects.using(db)
                    .filter(following_id=OuterRef("user_id"))
                    .values("following_id")
                    .annotate(total=Count("id"))
                    .values("total")[:1]
                )
                following_subquery = (
                    Follow.objects.using(db)
                    .filter(follower_id=OuterRef("user_id"))
                    .values("follower_id")
                    .annotate(total=Count("id"))
                    .values("total")[:1]
                )

                queryset = (
                    UserProfile.objects.using(db)
                    .select_related("user")
                    .annotate(
                        followers_count=Coalesce(
                            Subquery(followers_subquery, output_field=IntegerField()),
                            Value(0),
                        ),
                        following_count=Coalesce(
                            Subquery(following_subquery, output_field=IntegerField()),
                            Value(0),
                        ),
                    )
                )
                profile = get_object_or_404(queryset, user__username=username)
                return PublicProfileSerializer(profile).data

            return execute_with_replica_fallback(
                fetch_public_profile,
                operation="public_profile",
            )

        payload = get_or_set_cached_response(
            cache_key=cache_key,
            timeout=CacheTTL.PUBLIC_PROFILE,
            producer=produce_response,
        )
        return Response(payload, status=status.HTTP_200_OK)


class UserFollowersListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, username: str):
        def fetch_followers(db: str):
            target_user = get_object_or_404(
                User.objects.using(db).only("id", "username"),
                username=username,
            )
            followers = (
                User.objects.using(db)
                .filter(following_relations__following=target_user)
                .select_related("profile")
                .only("id", "username", "profile__bio", "profile__profile_image")
                .order_by("-following_relations__created_at", "-id")
            )
            paginator = StandardResultsSetPagination()
            page = paginator.paginate_queryset(followers, request, view=self)
            serializer = UserSummarySerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data).data

        payload = execute_with_replica_fallback(
            fetch_followers,
            operation="public_user_followers",
        )
        return Response(payload, status=status.HTTP_200_OK)


class UserFollowingListAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, username: str):
        def fetch_following(db: str):
            target_user = get_object_or_404(
                User.objects.using(db).only("id", "username"),
                username=username,
            )
            following = (
                User.objects.using(db)
                .filter(follower_relations__follower=target_user)
                .select_related("profile")
                .only("id", "username", "profile__bio", "profile__profile_image")
                .order_by("-follower_relations__created_at", "-id")
            )
            paginator = StandardResultsSetPagination()
            page = paginator.paginate_queryset(following, request, view=self)
            serializer = UserSummarySerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data).data

        payload = execute_with_replica_fallback(
            fetch_following,
            operation="public_user_following",
        )
        return Response(payload, status=status.HTTP_200_OK)