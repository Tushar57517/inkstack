from rest_framework.permissions import BasePermission


class IsCommentAuthor(BasePermission):
    """
    Object-level permission allowing only the comment author to edit or delete it.
    """

    def has_object_permission(self, request, view, obj) -> bool:
        return bool(request.user and request.user.is_authenticated and obj.author_id == request.user.id)