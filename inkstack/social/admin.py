from django.contrib import admin

from .models import Bookmark, Clap, Follow


@admin.register(Follow)
class FollowAdmin(admin.ModelAdmin):
    list_display = ("id", "follower", "following", "created_at")
    search_fields = ("follower__username", "following__username")


@admin.register(Clap)
class ClapAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "article", "count", "updated_at")
    search_fields = ("user__username", "article__title")


@admin.register(Bookmark)
class BookmarkAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "article", "created_at")
    search_fields = ("user__username", "article__title")