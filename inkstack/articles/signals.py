from django.db.models.signals import post_save
from django.dispatch import receiver

from articles.models import Article, FeedEntry
from articles.services.feed_service import FEED_BATCH_SIZE, get_author_follower_ids


@receiver(post_save, sender=Article)
def sync_feed_entries_on_article_save(sender, instance: Article, **kwargs) -> None:
    if (
        instance.status == Article.Status.PUBLISHED
        and instance.feed_distribution == Article.FeedDistribution.FANOUT
        and instance.published_at is not None
    ):
        follower_ids = get_author_follower_ids(instance.author_id)
        if not follower_ids:
            return
        batch = [
            FeedEntry(
                user_id=follower_id,
                article_id=instance.id,
                published_at=instance.published_at,
            )
            for follower_id in follower_ids
            if follower_id != instance.author_id
        ]
        if batch:
            FeedEntry.objects.bulk_create(
                batch,
                batch_size=FEED_BATCH_SIZE,
                ignore_conflicts=True,
            )
    else:
        FeedEntry.objects.filter(article_id=instance.id).delete()