from rest_framework.permissions import BasePermission


class IsArticleAuthor(BasePermission):
    """
    Object-level permission allowing only the article author to modify,
    delete, publish, or unpublish an article.
    """

    def has_object_permission(self, request, view, obj) -> bool:
        return bool(request.user and request.user.is_authenticated and obj.author_id == request.user.id)