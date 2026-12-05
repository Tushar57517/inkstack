import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from django.core.cache import cache
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError

logger = logging.getLogger("inkstack.cache")

REDIS_EXCEPTIONS = (RedisError, RedisConnectionError, ConnectionError, TimeoutError)


class CacheTTL:
    GLOBAL_FEED = 60
    PUBLIC_ARTICLE_LIST = 60
    ARTICLE_DETAIL = 300
    PUBLIC_PROFILE = 300
    AUTHOR_ARTICLE_LIST = 120
    TAG_LIST = 900
    TAG_ARTICLE_LIST = 120
    ARTICLE_COMMENTS = 45
    FOLLOWING_FEED = 45
    STAMPEDE_LOCK = 3


def normalize_query_params(
    query_params,
    allowed_keys: tuple[str, ...],
) -> str:
    normalized_pairs: list[tuple[str, str]] = []
    for key in sorted(allowed_keys):
        raw_val = query_params.get(key)
        if raw_val is None:
            continue
        cleaned = str(raw_val).strip()
        if cleaned == "":
            continue
        normalized_pairs.append((key, cleaned))

    if not normalized_pairs:
        return "default"

    encoded = urlencode(normalized_pairs)
    if len(encoded) > 96:
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
        return f"h:{digest}"
    return encoded


def safe_cache_get(key: str, default: Any = None) -> Any:
    try:
        return cache.get(key, default)
    except REDIS_EXCEPTIONS as exc:
        logger.warning("Redis read failed for key=%s: %s", key, exc)
        return default


def safe_cache_set(key: str, value: Any, timeout: int | None) -> bool:
    try:
        cache.set(key, value, timeout=timeout)
        return True
    except REDIS_EXCEPTIONS as exc:
        logger.warning("Redis write failed for key=%s: %s", key, exc)
        return False


def safe_cache_delete(key: str) -> bool:
    try:
        cache.delete(key)
        return True
    except REDIS_EXCEPTIONS as exc:
        logger.warning("Redis delete failed for key=%s: %s", key, exc)
        return False


def _digest_identifier(raw_value: str) -> str:
    return hashlib.sha256(raw_value.strip().lower().encode("utf-8")).hexdigest()[:24]


def get_generation(namespace_key: str) -> int:
    try:
        val = cache.get(namespace_key)
        if val is not None:
            return int(val)
        cache.add(namespace_key, 1, timeout=None)
        val = cache.get(namespace_key)
        return int(val) if val is not None else 1
    except REDIS_EXCEPTIONS as exc:
        logger.warning("Redis generation lookup failed for %s: %s", namespace_key, exc)
        return int(time.time())


def bump_generation(namespace_key: str) -> int | None:
    try:
        current = cache.get(namespace_key)
        next_gen = 2 if current is None else int(current) + 1
        cache.set(namespace_key, next_gen, timeout=None)
        return next_gen
    except REDIS_EXCEPTIONS as exc:
        logger.warning("Redis generation bump failed for %s: %s", namespace_key, exc)
        return None


def global_feed_gen_key() -> str:
    return "gen:feed:global"


def build_global_feed_key(query_params) -> str:
    gen = get_generation(global_feed_gen_key())
    params = normalize_query_params(query_params, ("cursor", "page_size"))
    return f"feed:global:gen:{gen}:{params}"


def public_articles_gen_key() -> str:
    return "gen:articles:public"


def build_public_articles_key(query_params) -> str:
    gen = get_generation(public_articles_gen_key())
    params = normalize_query_params(query_params, ("cursor", "page_size", "tag", "search"))
    return f"articles:public:gen:{gen}:{params}"


def build_article_detail_key(slug: str) -> str:
    return f"articles:detail:{_digest_identifier(slug)}"


def build_public_profile_key(username: str) -> str:
    return f"profiles:public:{_digest_identifier(username)}"


def author_articles_gen_key(username: str) -> str:
    return f"gen:articles:author:{_digest_identifier(username)}"


def build_author_articles_key(username: str, query_params) -> str:
    gen = get_generation(author_articles_gen_key(username))
    params = normalize_query_params(query_params, ("page", "page_size"))
    return f"articles:author:{_digest_identifier(username)}:gen:{gen}:{params}"


def tag_list_gen_key() -> str:
    return "gen:tags:list"


def build_tag_list_key(query_params) -> str:
    gen = get_generation(tag_list_gen_key())
    params = normalize_query_params(query_params, ("page", "page_size"))
    return f"tags:list:gen:{gen}:{params}"


def tag_articles_gen_key(tag_slug: str) -> str:
    return f"gen:tags:articles:{_digest_identifier(tag_slug)}"


def build_tag_articles_key(tag_slug: str, query_params) -> str:
    gen = get_generation(tag_articles_gen_key(tag_slug))
    params = normalize_query_params(query_params, ("page", "page_size"))
    return f"tags:articles:{_digest_identifier(tag_slug)}:gen:{gen}:{params}"


def article_comments_gen_key(article_slug: str) -> str:
    return f"gen:comments:article:{_digest_identifier(article_slug)}"


def build_article_comments_key(article_slug: str, query_params) -> str:
    gen = get_generation(article_comments_gen_key(article_slug))
    params = normalize_query_params(query_params, ("page", "page_size"))
    return f"comments:article:{_digest_identifier(article_slug)}:gen:{gen}:{params}"


def following_feed_gen_key(user_id: int) -> str:
    return f"gen:feed:following:user:{user_id}"


def build_following_feed_key(user_id: int, query_params) -> str:
    gen = get_generation(following_feed_gen_key(user_id))
    params = normalize_query_params(query_params, ("cursor", "page_size"))
    return f"feed:following:user:{user_id}:gen:{gen}:{params}"


def get_or_set_cached_response(
    cache_key: str,
    timeout: int,
    producer: Callable[[], dict[str, Any]],
    *,
    use_stampede_lock: bool = False,
) -> dict[str, Any]:
    cached_payload = safe_cache_get(cache_key)
    if cached_payload is not None:
        return cached_payload

    if not use_stampede_lock:
        fresh_payload = producer()
        safe_cache_set(cache_key, fresh_payload, timeout=timeout)
        return fresh_payload

    lock_key = f"lock:{cache_key}"
    lock_token = uuid.uuid4().hex
    lock_acquired = False

    try:
        lock_acquired = bool(cache.add(lock_key, lock_token, timeout=CacheTTL.STAMPEDE_LOCK))
    except REDIS_EXCEPTIONS as exc:
        logger.warning("Redis lock acquisition failed for %s: %s", lock_key, exc)
        return producer()

    if not lock_acquired:
        time.sleep(0.05)
        cached_payload = safe_cache_get(cache_key)
        if cached_payload is not None:
            return cached_payload
        return producer()

    try:
        cached_payload = safe_cache_get(cache_key)
        if cached_payload is not None:
            return cached_payload

        fresh_payload = producer()
        safe_cache_set(cache_key, fresh_payload, timeout=timeout)
        return fresh_payload
    finally:
        try:
            if cache.get(lock_key) == lock_token:
                cache.delete(lock_key)
        except REDIS_EXCEPTIONS as exc:
            logger.warning("Redis lock release failed for %s: %s", lock_key, exc)


def invalidate_article_caches(
    *,
    slug: str,
    author_username: str,
    tag_slugs: list[str] | set[str],
    follower_ids: list[int] | set[int] | None = None,
    invalidate_collections: bool = True,
) -> None:
    safe_cache_delete(build_article_detail_key(slug))

    if not invalidate_collections:
        return

    bump_generation(global_feed_gen_key())
    bump_generation(public_articles_gen_key())
    bump_generation(author_articles_gen_key(author_username))
    bump_generation(tag_list_gen_key())

    for tag_slug in set(tag_slugs):
        if tag_slug:
            bump_generation(tag_articles_gen_key(tag_slug))

    if follower_ids:
        for follower_id in set(follower_ids):
            bump_generation(following_feed_gen_key(follower_id))


def invalidate_profile_cache(username: str) -> None:
    safe_cache_delete(build_public_profile_key(username))


def invalidate_follow_caches(
    *,
    follower_id: int,
    follower_username: str,
    following_username: str,
) -> None:
    bump_generation(following_feed_gen_key(follower_id))
    safe_cache_delete(build_public_profile_key(follower_username))
    safe_cache_delete(build_public_profile_key(following_username))


def invalidate_clap_caches(
    *,
    article_slug: str,
    author_username: str,
    tag_slugs: list[str] | set[str],
) -> None:
    safe_cache_delete(build_article_detail_key(article_slug))
    bump_generation(global_feed_gen_key())
    bump_generation(public_articles_gen_key())
    bump_generation(author_articles_gen_key(author_username))
    for tag_slug in set(tag_slugs):
        if tag_slug:
            bump_generation(tag_articles_gen_key(tag_slug))


def invalidate_comment_caches(
    *,
    article_slug: str,
    author_username: str | None = None,
    tag_slugs: list[str] | set[str] | None = None,
    count_changed: bool = True,
) -> None:
    bump_generation(article_comments_gen_key(article_slug))
    if count_changed:
        safe_cache_delete(build_article_detail_key(article_slug))
        bump_generation(global_feed_gen_key())
        bump_generation(public_articles_gen_key())
        if author_username:
            bump_generation(author_articles_gen_key(author_username))
        if tag_slugs:
            for tag_slug in set(tag_slugs):
                if tag_slug:
                    bump_generation(tag_articles_gen_key(tag_slug))