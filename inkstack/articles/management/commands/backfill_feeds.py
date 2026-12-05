from django.core.management.base import BaseCommand
from django.db import transaction

from articles.models import Article, FeedEntry
from articles.services.feed_service import (
    FEED_BATCH_SIZE,
    determine_distribution_strategy,
)
from social.models import Follow


class Command(BaseCommand):
    help = (
        "Idempotently classify published articles (fanout vs hybrid) and backfill "
        "FeedEntry rows for existing published fanout articles."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size",
            type=int,
            default=FEED_BATCH_SIZE,
            help=f"Batch size for bulk_create inserts (default: {FEED_BATCH_SIZE}).",
        )
        parser.add_argument(
            "--reclassify",
            action="store_true",
            help="Recalculate feed_distribution on existing published articles using current follower counts.",
        )

    def handle(self, *args, **options):
        batch_size = max(1, int(options["batch_size"]))
        reclassify = bool(options["reclassify"])

        published_qs = (
            Article.objects.filter(
                status=Article.Status.PUBLISHED,
                published_at__isnull=False,
            )
            .only("id", "author_id", "published_at", "feed_distribution")
            .order_by("id")
        )

        processed_articles = 0
        created_entries = 0
        hybrid_articles = 0

        for article in published_qs.iterator(chunk_size=batch_size):
            processed_articles += 1
            distribution = article.feed_distribution

            if reclassify:
                new_dist = determine_distribution_strategy(article.author_id)
                if new_dist != distribution:
                    distribution = new_dist
                    Article.objects.filter(pk=article.pk).update(feed_distribution=distribution)

            if distribution == Article.FeedDistribution.HYBRID:
                hybrid_articles += 1
                FeedEntry.objects.filter(article_id=article.id).delete()
                continue

            follower_qs = (
                Follow.objects.filter(following_id=article.author_id)
                .exclude(follower_id=article.author_id)
                .values_list("follower_id", flat=True)
                .iterator(chunk_size=batch_size)
            )

            batch: list[FeedEntry] = []
            with transaction.atomic():
                for follower_id in follower_qs:
                    batch.append(
                        FeedEntry(
                            user_id=follower_id,
                            article_id=article.id,
                            published_at=article.published_at,
                        )
                    )
                    if len(batch) >= batch_size:
                        inserted = FeedEntry.objects.bulk_create(
                            batch,
                            batch_size=batch_size,
                            ignore_conflicts=True,
                        )
                        created_entries += len(inserted)
                        batch.clear()

                if batch:
                    inserted = FeedEntry.objects.bulk_create(
                        batch,
                        batch_size=batch_size,
                        ignore_conflicts=True,
                    )
                    created_entries += len(inserted)

        self.stdout.write(
            self.style.SUCCESS(
                f"Backfill complete: processed={processed_articles} published articles, "
                f"hybrid={hybrid_articles}, inserted_feed_entries={created_entries}."
            )
        )