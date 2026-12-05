from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from articles.services.outbox_dispatcher import dispatch_outbox_batch


class Command(BaseCommand):
    help = "Claim pending or abandoned outbox events and publish them to Celery/Redis."

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size",
            type=int,
            default=int(getattr(settings, "OUTBOX_DISPATCH_BATCH_SIZE", 100)),
            help="Maximum number of events to claim in one batch.",
        )
        parser.add_argument(
            "--claim-timeout",
            type=int,
            default=int(getattr(settings, "OUTBOX_CLAIM_TIMEOUT_SECONDS", 300)),
            help="Seconds before an in-progress claim is considered abandoned and recoverable.",
        )

    def handle(self, *args, **options):
        batch_size = max(1, int(options["batch_size"]))
        claim_timeout = max(1, int(options["claim_timeout"]))

        result = dispatch_outbox_batch(
            batch_size=batch_size,
            claim_timeout_seconds=claim_timeout,
        )

        if result.claimed == 0:
            self.stdout.write("No pending outbox events to dispatch.")
            return

        if result.failed > 0:
            for err in result.errors:
                self.stderr.write(self.style.ERROR(f"Dispatch error: {err}"))
            raise CommandError(
                f"Outbox dispatch completed with errors: claimed={result.claimed}, "
                f"published={result.published}, failed={result.failed}."
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Outbox dispatch complete: claimed={result.claimed}, published={result.published}."
            )
        )