import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from articles.models import OutboxEvent
from articles.tasks import (
    backfill_user_feed,
    generate_article_feed,
    remove_article_feed,
    remove_author_from_user_feed,
)

logger = logging.getLogger("inkstack.outbox")

EVENT_TASK_REGISTRY = {
    OutboxEvent.EventType.ARTICLE_PUBLISHED: generate_article_feed,
    OutboxEvent.EventType.ARTICLE_UNPUBLISHED: remove_article_feed,
    OutboxEvent.EventType.ARTICLE_DELETED: remove_article_feed,
    OutboxEvent.EventType.USER_FOLLOWED: backfill_user_feed,
    OutboxEvent.EventType.USER_UNFOLLOWED: remove_author_from_user_feed,
}


@dataclass
class DispatchResult:
    claimed: int
    published: int
    failed: int
    errors: list[str]


def claim_outbox_batch(
    *,
    batch_size: int | None = None,
    claim_timeout_seconds: int | None = None,
) -> tuple[uuid.UUID, list[OutboxEvent]]:
    """
    Claim a bounded batch of pending or abandoned-processing OutboxEvent rows
    using a short PostgreSQL transaction with `select_for_update(skip_locked=True)`.
    Database row locks are released immediately when this function returns, before
    any network calls to Redis/Celery occur.
    """
    resolved_batch = batch_size or int(getattr(settings, "OUTBOX_DISPATCH_BATCH_SIZE", 100))
    resolved_timeout = claim_timeout_seconds or int(
        getattr(settings, "OUTBOX_CLAIM_TIMEOUT_SECONDS", 300)
    )
    now = timezone.now()
    stale_cutoff = now - timedelta(seconds=resolved_timeout)
    claim_token = uuid.uuid4()

    with transaction.atomic():
        eligible_qs = (
            OutboxEvent.objects.select_for_update(skip_locked=True)
            .filter(
                Q(status=OutboxEvent.Status.PENDING)
                | Q(status=OutboxEvent.Status.PROCESSING, claimed_at__lt=stale_cutoff)
            )
            .order_by("created_at")[:resolved_batch]
        )
        claimed_events = list(eligible_qs)
        if not claimed_events:
            return claim_token, []

        claimed_ids = [ev.id for ev in claimed_events]
        OutboxEvent.objects.filter(pk__in=claimed_ids).update(
            status=OutboxEvent.Status.PROCESSING,
            claimed_at=now,
            claim_token=claim_token,
        )
        for ev in claimed_events:
            ev.status = OutboxEvent.Status.PROCESSING
            ev.claimed_at = now
            ev.claim_token = claim_token

    return claim_token, claimed_events


def dispatch_outbox_batch(
    *,
    batch_size: int | None = None,
    claim_timeout_seconds: int | None = None,
) -> DispatchResult:
    """
    At-least-once outbox dispatcher:
    1. Claim a bounded batch of pending / abandoned events in a short DB transaction.
    2. Publish each claimed event to Celery/Redis outside the DB transaction.
    3. Mark as `published` only if broker publication succeeds and claim_token still matches.
    4. Record retry_count and last_error on broker failure, transitioning to `failed`
       once OUTBOX_MAX_PUBLISH_RETRIES is reached.
    """
    max_publish_retries = int(getattr(settings, "OUTBOX_MAX_PUBLISH_RETRIES", 5))
    claim_token, claimed_events = claim_outbox_batch(
        batch_size=batch_size,
        claim_timeout_seconds=claim_timeout_seconds,
    )

    if not claimed_events:
        return DispatchResult(claimed=0, published=0, failed=0, errors=[])

    published_count = 0
    failed_count = 0
    errors: list[str] = []

    for event in claimed_events:
        task = EVENT_TASK_REGISTRY.get(event.event_type)
        if task is None:
            err_msg = f"Unsupported event_type '{event.event_type}'"
            OutboxEvent.objects.filter(
                pk=event.id,
                claim_token=claim_token,
                status=OutboxEvent.Status.PROCESSING,
            ).update(
                status=OutboxEvent.Status.FAILED,
                last_error=err_msg,
                claimed_at=None,
                claim_token=None,
            )
            failed_count += 1
            errors.append(f"{event.id}: {err_msg}")
            continue

        try:
            task.apply_async(
                kwargs={
                    "event_id": str(event.id),
                    "payload": event.payload,
                }
            )
        except Exception as exc:
            next_retry = event.retry_count + 1
            err_msg = f"{exc.__class__.__name__}: {exc}"[:1000]
            next_status = (
                OutboxEvent.Status.FAILED
                if next_retry >= max_publish_retries
                else OutboxEvent.Status.PENDING
            )
            OutboxEvent.objects.filter(
                pk=event.id,
                claim_token=claim_token,
                status=OutboxEvent.Status.PROCESSING,
            ).update(
                status=next_status,
                retry_count=next_retry,
                last_error=err_msg,
                claimed_at=None,
                claim_token=None,
            )
            logger.warning(
                "Outbox dispatch failed for event_id=%s type=%s retry=%s/%s: %s",
                event.id,
                event.event_type,
                next_retry,
                max_publish_retries,
                err_msg,
            )
            failed_count += 1
            errors.append(f"{event.id}: {err_msg}")
            continue

        updated = OutboxEvent.objects.filter(
            pk=event.id,
            claim_token=claim_token,
            status=OutboxEvent.Status.PROCESSING,
        ).update(
            status=OutboxEvent.Status.PUBLISHED,
            published_at=timezone.now(),
            claimed_at=None,
            claim_token=None,
        )
        if updated:
            published_count += 1

    return DispatchResult(
        claimed=len(claimed_events),
        published=published_count,
        failed=failed_count,
        errors=errors,
    )


def requeue_failed_outbox_events(*, event_ids: list[str] | None = None, limit: int = 100) -> int:
    """
    Reset eligible FAILED outbox events back to PENDING for safe reprocessing.
    """
    qs = OutboxEvent.objects.filter(status=OutboxEvent.Status.FAILED)
    if event_ids:
        qs = qs.filter(pk__in=event_ids)
    target_ids = list(qs.order_by("created_at").values_list("id", flat=True)[:limit])
    if not target_ids:
        return 0
    return OutboxEvent.objects.filter(pk__in=target_ids).update(
        status=OutboxEvent.Status.PENDING,
        retry_count=0,
        last_error="",
        claimed_at=None,
        claim_token=None,
    )