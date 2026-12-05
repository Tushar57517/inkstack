from rest_framework import serializers

from account.serializers import UserSummarySerializer

from .models import Comment


class CommentSerializer(serializers.ModelSerializer):
    author = UserSummarySerializer(read_only=True)

    class Meta:
        model = Comment
        fields = ["id", "article", "author", "content", "created_at", "updated_at"]
        read_only_fields = ["id", "article", "author", "created_at", "updated_at"]

    def validate_content(self, value: str) -> str:
        if not value.strip():
            raise serializers.ValidationError("Comment content cannot be blank.")
        return value