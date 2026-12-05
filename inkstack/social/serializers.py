from rest_framework import serializers

from articles.serializers import ArticleListSerializer

from .models import Bookmark, Clap, Follow


class FollowSerializer(serializers.ModelSerializer):
    follower = serializers.CharField(source="follower.username", read_only=True)
    following = serializers.CharField(source="following.username", read_only=True)

    class Meta:
        model = Follow
        fields = ["id", "follower", "following", "created_at"]


class ClapWriteSerializer(serializers.ModelSerializer):
    count = serializers.IntegerField(min_value=1, max_value=50)

    class Meta:
        model = Clap
        fields = ["count"]


class BookmarkSerializer(serializers.ModelSerializer):
    article = ArticleListSerializer(read_only=True)

    class Meta:
        model = Bookmark
        fields = ["id", "article", "created_at"]