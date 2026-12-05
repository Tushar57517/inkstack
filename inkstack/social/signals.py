from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from articles.services.feed_service import (
    backfill_feed_entries_for_follow,
    remove_feed_entries_for_unfollow,
)

from .models import Follow


@receiver(post_save, sender=Follow)
def handle_follow_created(sender, instance: Follow, created: bool, **kwargs) -> None:
    if created:
        backfill_feed_entries_for_follow(
            follower_id=instance.follower_id,
            author_id=instance.following_id,
        )


@receiver(post_delete, sender=Follow)
def handle_follow_deleted(sender, instance: Follow, **kwargs) -> None:
    remove_feed_entries_for_unfollow(
        follower_id=instance.follower_id,
        author_id=instance.following_id,
    )