import logging
import uuid
from typing import Any

from celery import shared_task
from django.db import DatabaseError, IntegrityError, OperationalError, transaction
from redis.exceptions import RedisError

from articles.models import OutboxEvent, ProcessedEvent
from articles.services.feed_service import (
    execute_backfill_for_follow,
    execute_cleanup_for_article,
    execute_fanout_for_article,
    execute_remove_author_from_user_feed,
    invalidate_follower_following_feeds_batched,
)
from inkstack.cache import bump_generation, following_feed_gen_key

logger = logging.getLogger("inkstack.tasks")

TRANSIENT_EXCEPTIONS = (OperationalError, DatabaseError, RedisError, ConnectionError, TimeoutError)


class PermanentTaskError(ValueError):
    """Non-retriable payload or domain validation error."""


def _parse_event_uuid(raw_event_id: str) -> uuid.UUID:
    if not raw_event_id or not isinstance(raw_event_id, str):
        raise PermanentTaskError("Missing or non-string event_id.")
    try:
        return uuid.UUID(raw_event_id)
    except ValueError as exc:
        raise PermanentTaskError(f"Invalid event_id UUID: {raw_event_id}") from exc


def _require_int(payload: dict[str, Any], key: str) -> int:
    if not isinstance(payload, dict) or key not in payload:
        raise PermanentTaskError(f"Missing required payload field '{key}'.")
    val = payload[key]
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise PermanentTaskError(f"Invalid positive integer for '{key}': {val!r}")
    return val


def _record_exhausted_failure(event_id: str, task_name: str, exc: BaseException) -> None:
    try:
        parsed_uuid = uuid.UUID(str(event_id))
    except ValueError:
        return

    error_msg = f"[{task_name}] {exc.__class__.__name__}: {exc}"[:1000]
    OutboxEvent.objects.filter(pk=parsed_uuid).update(
        status=OutboxEvent.Status.FAILED,
        last_error=error_msg,
    )


@shared_task(
    bind=True,
    name="articles.tasks.generate_article_feed",
    autoretry_for=TRANSIENT_EXCEPTIONS,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=5,
)
def generate_article_feed(self, event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    consumer_name = "articles.generate_article_feed"
    article_id = payload.get("article_id") if isinstance(payload, dict) else None

    try:
        event_uuid = _parse_event_uuid(event_id)
        article_id = _require_int(payload, "article_id")
        publication_version = _require_int(payload, "publication_version")

        logger.info(
            "Processing event_id=%s task=%s article_id=%s version=%s attempt=%s",
            event_id,
            self.name,
            article_id,
            publication_version,
            self.request.retries + 1,
        )

        with transaction.atomic():
            if ProcessedEvent.objects.filter(
                event_id=event_uuid,
                consumer_name=consumer_name,
            ).exists():
                return {"status": "duplicate_skipped", "event_id": event_id}

            applied, author_id = execute_fanout_for_article(
                article_id=article_id,
                publication_version=publication_version,
            )
            ProcessedEvent.objects.create(
                event_id=event_uuid,
                consumer_name=consumer_name,
            )

        if applied and author_id is not None:
            invalidate_follower_following_feeds_batched(author_id)

        return {
            "status": "processed" if applied else "stale_or_hybrid_skipped",
            "event_id": event_id,
        }
    except IntegrityError:
        return {"status": "duplicate_skipped", "event_id": event_id}
    except PermanentTaskError as exc:
        logger.error(
            "Permanent failure event_id=%s task=%s error=%s",
            event_id,
            self.name,
            exc,
        )
        _record_exhausted_failure(event_id, self.name, exc)
        raise
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            logger.error(
                "Exhausted retries event_id=%s task=%s article_id=%s attempt=%s error=%s",
                event_id,
                self.name,
                article_id,
                self.request.retries + 1,
                exc,
            )
            _record_exhausted_failure(event_id, self.name, exc)
        raise


@shared_task(
    bind=True,
    name="articles.tasks.remove_article_feed",
    autoretry_for=TRANSIENT_EXCEPTIONS,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=5,
)
def remove_article_feed(self, event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    consumer_name = "articles.remove_article_feed"
    event_uuid = _parse_event_uuid(event_id)
    article_id = _require_int(payload, "article_id")
    publication_version = int(payload.get("publication_version", 0))
    author_id = payload.get("author_id")

    logger.info(
        "Processing event_id=%s task=%s article_id=%s version=%s attempt=%s",
        event_id,
        self.name,
        article_id,
        publication_version,
        self.request.retries + 1,
    )

    try:
        with transaction.atomic():
            if ProcessedEvent.objects.filter(
                event_id=event_uuid,
                consumer_name=consumer_name,
            ).exists():
                return {"status": "duplicate_skipped", "event_id": event_id}

            cleaned = execute_cleanup_for_article(
                article_id=article_id,
                publication_version=publication_version,
            )
            ProcessedEvent.objects.create(
                event_id=event_uuid,
                consumer_name=consumer_name,
            )

        if cleaned and isinstance(author_id, int) and not isinstance(author_id, bool) and author_id > 0:
            invalidate_follower_following_feeds_batched(author_id)

        return {
            "status": "processed" if cleaned else "stale_skipped",
            "event_id": event_id,
        }
    except IntegrityError:
        return {"status": "duplicate_skipped", "event_id": event_id}
    except PermanentTaskError as exc:
        logger.error(
            "Permanent failure event_id=%s task=%s error=%s",
            event_id,
            self.name,
            exc,
        )
        _record_exhausted_failure(event_id, self.name, exc)
        raise
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            logger.error(
                "Exhausted retries event_id=%s task=%s article_id=%s attempt=%s error=%s",
                event_id,
                self.name,
                article_id,
                self.request.retries + 1,
                exc,
            )
            _record_exhausted_failure(event_id, self.name, exc)
        raise


@shared_task(
    bind=True,
    name="articles.tasks.backfill_user_feed",
    autoretry_for=TRANSIENT_EXCEPTIONS,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=5,
)
def backfill_user_feed(self, event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    consumer_name = "articles.backfill_user_feed"
    event_uuid = _parse_event_uuid(event_id)
    follower_id = _require_int(payload, "follower_id")
    following_id = _require_int(payload, "following_id")

    logger.info(
        "Processing event_id=%s task=%s follower_id=%s following_id=%s attempt=%s",
        event_id,
        self.name,
        follower_id,
        following_id,
        self.request.retries + 1,
    )

    try:
        with transaction.atomic():
            if ProcessedEvent.objects.filter(
                event_id=event_uuid,
                consumer_name=consumer_name,
            ).exists():
                return {"status": "duplicate_skipped", "event_id": event_id}

            backfilled = execute_backfill_for_follow(
                follower_id=follower_id,
                following_id=following_id,
            )
            ProcessedEvent.objects.create(
                event_id=event_uuid,
                consumer_name=consumer_name,
            )

        if backfilled:
            bump_generation(following_feed_gen_key(follower_id))

        return {
            "status": "processed" if backfilled else "unfollowed_skipped",
            "event_id": event_id,
        }
    except IntegrityError:
        return {"status": "duplicate_skipped", "event_id": event_id}
    except PermanentTaskError as exc:
        logger.error(
            "Permanent failure event_id=%s task=%s error=%s",
            event_id,
            self.name,
            exc,
        )
        _record_exhausted_failure(event_id, self.name, exc)
        raise
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            logger.error(
                "Exhausted retries event_id=%s task=%s follower_id=%s attempt=%s error=%s",
                event_id,
                self.name,
                follower_id,
                self.request.retries + 1,
                exc,
            )
            _record_exhausted_failure(event_id, self.name, exc)
        raise


@shared_task(
    bind=True,
    name="articles.tasks.remove_author_from_user_feed",
    autoretry_for=TRANSIENT_EXCEPTIONS,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=5,
)
def remove_author_from_user_feed(self, event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    consumer_name = "articles.remove_author_from_user_feed"
    event_uuid = _parse_event_uuid(event_id)
    follower_id = _require_int(payload, "follower_id")
    following_id = _require_int(payload, "following_id")

    logger.info(
        "Processing event_id=%s task=%s follower_id=%s following_id=%s attempt=%s",
        event_id,
        self.name,
        follower_id,
        following_id,
        self.request.retries + 1,
    )

    try:
        with transaction.atomic():
            if ProcessedEvent.objects.filter(
                event_id=event_uuid,
                consumer_name=consumer_name,
            ).exists():
                return {"status": "duplicate_skipped", "event_id": event_id}

            execute_remove_author_from_user_feed(
                follower_id=follower_id,
                following_id=following_id,
            )
            ProcessedEvent.objects.create(
                event_id=event_uuid,
                consumer_name=consumer_name,
            )

        bump_generation(following_feed_gen_key(follower_id))
        return {"status": "processed", "event_id": event_id}
    except IntegrityError:
        return {"status": "duplicate_skipped", "event_id": event_id}
    except PermanentTaskError as exc:
        logger.error(
            "Permanent failure event_id=%s task=%s error=%s",
            event_id,
            self.name,
            exc,
        )
        _record_exhausted_failure(event_id, self.name, exc)
        raise
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            logger.error(
                "Exhausted retries event_id=%s task=%s follower_id=%s attempt=%s error=%s",
                event_id,
                self.name,
                follower_id,
                self.request.retries + 1,
                exc,
            )
            _record_exhausted_failure(event_id, self.name, exc)
        raise