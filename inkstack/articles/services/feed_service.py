import base64
import binascii
import json
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from articles.models import Article, FeedEntry, OutboxEvent
from inkstack.cache import bump_generation, following_feed_gen_key
from social.models import Follow

FEED_BATCH_SIZE = 1000
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 50


def get_celebrity_threshold() -> int:
    return int(getattr(settings, "FEED_CELEBRITY_THRESHOLD", 10000))


def determine_distribution_strategy(author_id: int) -> str:
    follower_count = Follow.objects.filter(following_id=author_id).count()
    if follower_count >= get_celebrity_threshold():
        return Article.FeedDistribution.HYBRID
    return Article.FeedDistribution.FANOUT


def iter_author_follower_ids(author_id: int, batch_size: int = FEED_BATCH_SIZE):
    return (
        Follow.objects.filter(following_id=author_id)
        .exclude(follower_id=author_id)
        .values_list("follower_id", flat=True)
        .iterator(chunk_size=batch_size)
    )


def invalidate_follower_following_feeds_batched(
    author_id: int,
    batch_size: int = FEED_BATCH_SIZE,
) -> int:
    """
    Invalidate per-user following-feed generation keys for an author's followers
    using bounded iterator chunks rather than loading all follower IDs into memory.
    """
    invalidated = 0
    for follower_id in iter_author_follower_ids(author_id, batch_size=batch_size):
        bump_generation(following_feed_gen_key(follower_id))
        invalidated += 1
    return invalidated


def publish_article_with_outbox(article: Article) -> Article:
    """
    Atomically publish an article, increment publication_version, determine its
    distribution strategy, and record an `article.published` OutboxEvent.
    """
    with transaction.atomic():
        locked_article = Article.objects.select_for_update().get(pk=article.pk)
        locked_article.status = Article.Status.PUBLISHED
        locked_article.publication_version += 1
        if locked_article.published_at is None:
            locked_article.published_at = timezone.now()

        strategy = determine_distribution_strategy(locked_article.author_id)
        locked_article.feed_distribution = strategy
        locked_article.save(
            update_fields=[
                "status",
                "publication_version",
                "published_at",
                "feed_distribution",
                "updated_at",
            ]
        )

        OutboxEvent.objects.create(
            event_type=OutboxEvent.EventType.ARTICLE_PUBLISHED,
            aggregate_type="article",
            aggregate_id=str(locked_article.id),
            payload={
                "article_id": locked_article.id,
                "author_id": locked_article.author_id,
                "publication_version": locked_article.publication_version,
                "feed_distribution": locked_article.feed_distribution,
            },
        )

    return locked_article


def unpublish_article_with_outbox(article: Article) -> Article:
    """
    Atomically unpublish an article and record an `article.unpublished` OutboxEvent.
    Physical FeedEntry cleanup runs asynchronously via Celery.
    """
    with transaction.atomic():
        locked_article = Article.objects.select_for_update().get(pk=article.pk)
        locked_article.status = Article.Status.DRAFT
        locked_article.published_at = None
        locked_article.save(update_fields=["status", "published_at", "updated_at"])

        OutboxEvent.objects.create(
            event_type=OutboxEvent.EventType.ARTICLE_UNPUBLISHED,
            aggregate_type="article",
            aggregate_id=str(locked_article.id),
            payload={
                "article_id": locked_article.id,
                "author_id": locked_article.author_id,
                "publication_version": locked_article.publication_version,
            },
        )

    return locked_article


def record_article_deleted_outbox(
    *,
    article_id: int,
    author_id: int,
    publication_version: int,
) -> OutboxEvent:
    return OutboxEvent.objects.create(
        event_type=OutboxEvent.EventType.ARTICLE_DELETED,
        aggregate_type="article",
        aggregate_id=str(article_id),
        payload={
            "article_id": article_id,
            "author_id": author_id,
            "publication_version": publication_version,
        },
    )


def record_user_followed_outbox(*, follower_id: int, following_id: int) -> OutboxEvent:
    return OutboxEvent.objects.create(
        event_type=OutboxEvent.EventType.USER_FOLLOWED,
        aggregate_type="follow",
        aggregate_id=f"{follower_id}:{following_id}",
        payload={
            "follower_id": follower_id,
            "following_id": following_id,
        },
    )


def record_user_unfollowed_outbox(*, follower_id: int, following_id: int) -> OutboxEvent:
    return OutboxEvent.objects.create(
        event_type=OutboxEvent.EventType.USER_UNFOLLOWED,
        aggregate_type="follow",
        aggregate_id=f"{follower_id}:{following_id}",
        payload={
            "follower_id": follower_id,
            "following_id": following_id,
        },
    )


# --- Worker Execution Helpers (Invoked by Idempotent Celery Consumers) ---


def execute_fanout_for_article(
    *,
    article_id: int,
    publication_version: int,
    batch_size: int = FEED_BATCH_SIZE,
) -> tuple[bool, int | None]:
    """
    Validate current article state & version, then materialize FeedEntry rows
    in bounded batches if the article is still published at `publication_version`
    and uses `fanout` distribution.

    Returns (applied, author_id).
    """
    article = (
        Article.objects.filter(pk=article_id)
        .only(
            "id",
            "author_id",
            "status",
            "publication_version",
            "feed_distribution",
            "published_at",
        )
        .first()
    )
    if article is None:
        return False, None

    if (
        article.status != Article.Status.PUBLISHED
        or article.publication_version != publication_version
        or article.feed_distribution != Article.FeedDistribution.FANOUT
        or article.published_at is None
    ):
        return False, article.author_id

    batch: list[FeedEntry] = []
    for follower_id in iter_author_follower_ids(article.author_id, batch_size=batch_size):
        batch.append(
            FeedEntry(
                user_id=follower_id,
                article_id=article.id,
                published_at=article.published_at,
            )
        )
        if len(batch) >= batch_size:
            FeedEntry.objects.bulk_create(
                batch,
                batch_size=batch_size,
                ignore_conflicts=True,
            )
            batch.clear()

    if batch:
        FeedEntry.objects.bulk_create(
            batch,
            batch_size=batch_size,
            ignore_conflicts=True,
        )

    return True, article.author_id


def execute_cleanup_for_article(
    *,
    article_id: int,
    publication_version: int,
) -> bool:
    """
    Safely remove FeedEntry rows for an unpublished or deleted article without
    affecting a newer valid publication version.
    """
    article = (
        Article.objects.filter(pk=article_id)
        .only("id", "status", "publication_version")
        .first()
    )
    if article is not None:
        if (
            article.status == Article.Status.PUBLISHED
            and article.publication_version > publication_version
        ):
            # Stale unpublish event arriving after a newer republish
            return False

    FeedEntry.objects.filter(article_id=article_id).delete()
    return True


def execute_backfill_for_follow(
    *,
    follower_id: int,
    following_id: int,
    batch_size: int = FEED_BATCH_SIZE,
) -> bool:
    """
    Backfill historical FeedEntry rows for published FANOUT articles authored by
    `following_id` if the Follow relationship still exists.
    """
    if follower_id == following_id:
        return False

    still_following = Follow.objects.filter(
        follower_id=follower_id,
        following_id=following_id,
    ).exists()
    if not still_following:
        return False

    fanout_articles = (
        Article.objects.filter(
            author_id=following_id,
            status=Article.Status.PUBLISHED,
            feed_distribution=Article.FeedDistribution.FANOUT,
            published_at__isnull=False,
        )
        .only("id", "published_at")
        .order_by("-published_at", "-id")
        .iterator(chunk_size=batch_size)
    )

    batch: list[FeedEntry] = []
    for art in fanout_articles:
        batch.append(
            FeedEntry(
                user_id=follower_id,
                article_id=art.id,
                published_at=art.published_at,
            )
        )
        if len(batch) >= batch_size:
            FeedEntry.objects.bulk_create(
                batch,
                batch_size=batch_size,
                ignore_conflicts=True,
            )
            batch.clear()

    if batch:
        FeedEntry.objects.bulk_create(
            batch,
            batch_size=batch_size,
            ignore_conflicts=True,
        )

    return True


def execute_remove_author_from_user_feed(
    *,
    follower_id: int,
    following_id: int,
) -> int:
    """
    Remove FeedEntry rows in `follower_id`'s feed authored by `following_id`,
    unless the user has since re-followed that author.
    """
    re_followed = Follow.objects.filter(
        follower_id=follower_id,
        following_id=following_id,
    ).exists()
    if re_followed:
        return 0

    deleted_count, _ = FeedEntry.objects.filter(
        user_id=follower_id,
        article__author_id=following_id,
    ).delete()
    return deleted_count


# --- Cursor Encoding & Hybrid Feed Merge ---


def encode_merged_cursor(published_at: datetime, article_id: int) -> str:
    payload = {
        "p": published_at.isoformat(),
        "i": int(article_id),
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_merged_cursor(cursor_str: str) -> tuple[datetime, int]:
    if not cursor_str or not isinstance(cursor_str, str):
        raise ValidationError({"cursor": "Invalid cursor."})

    try:
        padding = "=" * (-len(cursor_str) % 4)
        decoded_bytes = base64.urlsafe_b64decode((cursor_str + padding).encode("ascii"))
        data = json.loads(decoded_bytes.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValidationError({"cursor": "Invalid cursor."}) from exc

    if not isinstance(data, dict) or "p" not in data or "i" not in data:
        raise ValidationError({"cursor": "Invalid cursor."})

    raw_ts = data["p"]
    raw_id = data["i"]

    if not isinstance(raw_ts, str) or isinstance(raw_id, bool) or not isinstance(raw_id, int):
        raise ValidationError({"cursor": "Invalid cursor."})

    parsed_dt = parse_datetime(raw_ts)
    if parsed_dt is None:
        raise ValidationError({"cursor": "Invalid cursor."})

    if timezone.is_naive(parsed_dt):
        parsed_dt = timezone.make_aware(parsed_dt, timezone.utc)

    if raw_id <= 0:
        raise ValidationError({"cursor": "Invalid cursor."})

    return parsed_dt, raw_id


def resolve_page_size(query_params) -> int:
    raw_size = query_params.get("page_size")
    if raw_size is None or str(raw_size).strip() == "":
        return DEFAULT_PAGE_SIZE

    try:
        parsed = int(raw_size)
    except (TypeError, ValueError) as exc:
        raise ValidationError({"page_size": "A valid integer is required."}) from exc

    if parsed < 1:
        raise ValidationError({"page_size": "Ensure this value is greater than or equal to 1."})

    return min(parsed, MAX_PAGE_SIZE)


def fetch_merged_following_page(
    *,
    user_id: int,
    base_articles_queryset,
    query_params,
    request_path: str,
) -> dict[str, Any]:
    """
    Merge bounded slices from:
      Source A: Materialized FeedEntry rows for `user_id` (restricted to currently
                followed authors & published articles so pending unfollow/unpublish
                cleanups never leak stale entries)
      Source B: Published HYBRID articles from authors followed by `user_id`

    Sorted newest-first by (-published_at, -article_id), deduplicated, and
    cursor-paginated without loading the full feed into memory.
    """
    page_size = resolve_page_size(query_params)
    cursor_param = query_params.get("cursor")
    cursor_pos: tuple[datetime, int] | None = None
    if cursor_param is not None and str(cursor_param).strip() != "":
        cursor_pos = decode_merged_cursor(str(cursor_param).strip())

    fetch_limit = page_size + 1
    followed_author_ids = Follow.objects.filter(follower_id=user_id).values("following_id")

    # Source A: Materialized FeedEntry rows guarded by current Follow & PUBLISHED status
    entry_qs = FeedEntry.objects.filter(
        user_id=user_id,
        article__status=Article.Status.PUBLISHED,
        article__author_id__in=followed_author_ids,
    )
    if cursor_pos is not None:
        c_pub, c_id = cursor_pos
        entry_qs = entry_qs.filter(
            Q(published_at__lt=c_pub) | Q(published_at=c_pub, article_id__lt=c_id)
        )

    entry_rows = list(
        entry_qs.order_by("-published_at", "-article_id").values_list(
            "published_at", "article_id"
        )[:fetch_limit]
    )

    # Source B: Hybrid articles from followed authors
    hybrid_qs = Article.objects.filter(
        author_id__in=followed_author_ids,
        status=Article.Status.PUBLISHED,
        feed_distribution=Article.FeedDistribution.HYBRID,
        published_at__isnull=False,
    )
    if cursor_pos is not None:
        c_pub, c_id = cursor_pos
        hybrid_qs = hybrid_qs.filter(
            Q(published_at__lt=c_pub) | Q(published_at=c_pub, id__lt=c_id)
        )

    hybrid_rows = list(
        hybrid_qs.order_by("-published_at", "-id").values_list(
            "published_at", "id"
        )[:fetch_limit]
    )

    merged: list[tuple[datetime, int]] = []
    seen_ids: set[int] = set()
    i, j = 0, 0
    len_a, len_b = len(entry_rows), len(hybrid_rows)

    while (i < len_a or j < len_b) and len(merged) < fetch_limit:
        if i < len_a and j < len_b:
            key_a = (entry_rows[i][0], entry_rows[i][1])
            key_b = (hybrid_rows[j][0], hybrid_rows[j][1])
            if key_a >= key_b:
                cand_pub, cand_id = entry_rows[i]
                i += 1
            else:
                cand_pub, cand_id = hybrid_rows[j]
                j += 1
        elif i < len_a:
            cand_pub, cand_id = entry_rows[i]
            i += 1
        else:
            cand_pub, cand_id = hybrid_rows[j]
            j += 1

        if cand_id in seen_ids:
            continue
        seen_ids.add(cand_id)
        merged.append((cand_pub, cand_id))

    has_next = len(merged) > page_size
    page_pairs = merged[:page_size]

    next_url: str | None = None
    if has_next and page_pairs:
        last_pub, last_id = page_pairs[-1]
        next_cursor = encode_merged_cursor(last_pub, last_id)
        params: dict[str, str] = {"cursor": next_cursor}
        if "page_size" in query_params and str(query_params.get("page_size")).strip() != "":
            params["page_size"] = str(page_size)
        next_url = f"{request_path}?{urlencode(params)}"

    if not page_pairs:
        return {
            "next": None,
            "previous": None,
            "_ordered_articles": [],
        }

    ordered_ids = [art_id for _, art_id in page_pairs]
    articles_by_id = {
        art.id: art
        for art in base_articles_queryset.filter(
            id__in=ordered_ids,
            status=Article.Status.PUBLISHED,
        )
    }
    ordered_articles = [
        articles_by_id[art_id] for art_id in ordered_ids if art_id in articles_by_id
    ]

    return {
        "next": next_url,
        "previous": None,
        "_ordered_articles": ordered_articles,
    }