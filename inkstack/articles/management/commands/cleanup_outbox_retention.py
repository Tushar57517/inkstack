from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from articles.models import OutboxEvent, ProcessedEvent
from inkstack.db_routing import primary_only


class Command(BaseCommand):
    help = "Delete expired published OutboxEvent and ProcessedEvent rows in bounded batches."

    def add_arguments(self, parser):
        parser.add_argument(
            "--outbox-days",
            type=int,
            default=getattr(settings, "OUTBOX_RETENTION_DAYS", 14),
        )
        parser.add_argument(
            "--processed-days",
            type=int,
            default=getattr(settings, "PROCESSED_EVENT_RETENTION_DAYS", 30),
        )
        parser.add_argument("--batch-size", type=int, default=1000)

    def handle(self, *args, **options):
        outbox_cutoff = timezone.now() - timedelta(days=options["outbox_days"])
        processed_cutoff = timezone.now() - timedelta(days=options["processed_days"])
        batch_size = max(1, options["batch_size"])

        deleted_outbox = 0
        deleted_processed = 0

        with primary_only():
            while True:
                ids = list(
                    OutboxEvent.objects.using("default")
                    .filter(
                        status=OutboxEvent.Status.PUBLISHED,
                        published_at__lt=outbox_cutoff,
                    )
                    .values_list("id", flat=True)[:batch_size]
                )
                if not ids:
                    break
                count, _ = OutboxEvent.objects.using("default").filter(id__in=ids).delete()
                deleted_outbox += count

            while True:
                ids = list(
                    ProcessedEvent.objects.using("default")
                    .filter(processed_at__lt=processed_cutoff)
                    .values_list("id", flat=True)[:batch_size]
                )
                if not ids:
                    break
                count, _ = ProcessedEvent.objects.using("default").filter(id__in=ids).delete()
                deleted_processed += count

        self.stdout.write(
            self.style.SUCCESS(
                f"Retention cleanup complete: deleted_outbox={deleted_outbox}, "
                f"deleted_processed={deleted_processed}."
            )
        )