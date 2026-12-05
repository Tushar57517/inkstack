from django.contrib import admin

from .models import Comment


@admin.register(Comment)
class CommentAdmin(admin.ModelAdmin):
    list_display = ("id", "article", "author", "created_at", "updated_at")
    search_fields = ("content", "author__username", "article__title")
    readonly_fields = ("created_at", "updated_at")