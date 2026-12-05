from django.core.management.base import BaseCommand

from articles.services.outbox_dispatcher import requeue_failed_outbox_events


class Command(BaseCommand):
    help = "Requeue failed outbox events back to pending for reprocessing."

    def add_arguments(self, parser):
        parser.add_argument(
            "--event-id",
            action="append",
            dest="event_ids",
            help="Specific OutboxEvent UUID to requeue (may be passed multiple times).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=100,
            help="Maximum number of failed events to requeue (default: 100).",
        )

    def handle(self, *args, **options):
        event_ids = options.get("event_ids")
        limit = max(1, int(options["limit"]))
        count = requeue_failed_outbox_events(event_ids=event_ids, limit=limit)
        self.stdout.write(self.style.SUCCESS(f"Requeued {count} failed outbox event(s)."))