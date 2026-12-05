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

from articles.models import Article, FeedEntry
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


def get_author_follower_ids(author_id: int) -> list[int]:
    return list(
        Follow.objects.filter(following_id=author_id).values_list("follower_id", flat=True)
    )


def publish_article_with_fanout(article: Article) -> tuple[Article, list[int]]:
    """
    Publish an article atomically:
    1. Set status='published' and published_at (if unset).
    2. Calculate distribution strategy from current follower count.
    3. Persist article and fan out FeedEntry rows in batches if strategy == 'fanout'.
       If strategy == 'hybrid', ensure no FeedEntry rows exist for this article.
    Returns (published_article, follower_ids) for post-commit cache invalidation.
    """
    with transaction.atomic():
        locked_article = Article.objects.select_for_update().get(pk=article.pk)
        locked_article.status = Article.Status.PUBLISHED
        if locked_article.published_at is None:
            locked_article.published_at = timezone.now()

        strategy = determine_distribution_strategy(locked_article.author_id)
        locked_article.feed_distribution = strategy
        locked_article.save(
            update_fields=["status", "published_at", "feed_distribution", "updated_at"]
        )

        follower_ids = get_author_follower_ids(locked_article.author_id)

        if strategy == Article.FeedDistribution.FANOUT:
            if follower_ids:
                batch: list[FeedEntry] = []
                for follower_id in follower_ids:
                    if follower_id == locked_article.author_id:
                        continue
                    batch.append(
                        FeedEntry(
                            user_id=follower_id,
                            article_id=locked_article.id,
                            published_at=locked_article.published_at,
                        )
                    )
                    if len(batch) >= FEED_BATCH_SIZE:
                        FeedEntry.objects.bulk_create(
                            batch,
                            batch_size=FEED_BATCH_SIZE,
                            ignore_conflicts=True,
                        )
                        batch.clear()
                if batch:
                    FeedEntry.objects.bulk_create(
                        batch,
                        batch_size=FEED_BATCH_SIZE,
                        ignore_conflicts=True,
                    )
        else:
            FeedEntry.objects.filter(article_id=locked_article.id).delete()

    return locked_article, follower_ids


def unpublish_article_and_cleanup(article: Article) -> tuple[Article, list[int]]:
    """
    Unpublish an article atomically, clear published_at per existing project
    behavior, and remove all materialized FeedEntry rows.
    Returns (unpublished_article, follower_ids) for post-commit cache invalidation.
    """
    with transaction.atomic():
        locked_article = Article.objects.select_for_update().get(pk=article.pk)
        locked_article.status = Article.Status.DRAFT
        locked_article.published_at = None
        locked_article.save(update_fields=["status", "published_at", "updated_at"])
        FeedEntry.objects.filter(article_id=locked_article.id).delete()
        follower_ids = get_author_follower_ids(locked_article.author_id)

    return locked_article, follower_ids


def backfill_feed_entries_for_follow(follower_id: int, author_id: int) -> int:
    """
    Generate historical FeedEntry records for currently published FANOUT articles
    authored by `author_id` when `follower_id` follows them.
    """
    if follower_id == author_id:
        return 0

    fanout_articles = (
        Article.objects.filter(
            author_id=author_id,
            status=Article.Status.PUBLISHED,
            feed_distribution=Article.FeedDistribution.FANOUT,
            published_at__isnull=False,
        )
        .only("id", "published_at")
        .order_by("-published_at", "-id")
        .iterator(chunk_size=FEED_BATCH_SIZE)
    )

    inserted = 0
    batch: list[FeedEntry] = []
    for art in fanout_articles:
        batch.append(
            FeedEntry(
                user_id=follower_id,
                article_id=art.id,
                published_at=art.published_at,
            )
        )
        if len(batch) >= FEED_BATCH_SIZE:
            created = FeedEntry.objects.bulk_create(
                batch,
                batch_size=FEED_BATCH_SIZE,
                ignore_conflicts=True,
            )
            inserted += len(created)
            batch.clear()

    if batch:
        created = FeedEntry.objects.bulk_create(
            batch,
            batch_size=FEED_BATCH_SIZE,
            ignore_conflicts=True,
        )
        inserted += len(created)

    return inserted


def remove_feed_entries_for_unfollow(follower_id: int, author_id: int) -> int:
    """
    Remove all FeedEntry records in `follower_id`'s feed authored by `author_id`.
    """
    deleted_count, _ = FeedEntry.objects.filter(
        user_id=follower_id,
        article__author_id=author_id,
    ).delete()
    return deleted_count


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
      Source A: Materialized FeedEntry rows for `user_id`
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

    # Source A: Generated FeedEntry rows for authenticated user
    entry_qs = FeedEntry.objects.filter(
        user_id=user_id,
        article__status=Article.Status.PUBLISHED,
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
    followed_author_ids = Follow.objects.filter(follower_id=user_id).values("following_id")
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

    # Bounded two-pointer merge with deduplication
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