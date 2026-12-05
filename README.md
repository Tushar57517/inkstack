# InkStack API

InkStack is a multi-service blogging and social publishing backend built with Django and Django REST Framework. Developed across six incremental engineering phases, it progresses from a clean RESTful MVP into a horizontally read-scalable backend featuring composite PostgreSQL indexing, cursor pagination, Redis cache-aside with generation-based invalidation, hybrid feed generation, a transactional outbox with idempotent Celery workers, PgBouncer transaction pooling, and PostgreSQL streaming read replicas.

---

## Table of Contents

1. [Project Overview](#project-overview)
2. [Key Features](#key-features)
3. [Technology Stack](#technology-stack)
4. [Architecture Overview](#architecture-overview)
5. [Completed Development Phases (Phases 1–6)](#completed-development-phases-phases-16)
6. [Database Design and Relationships](#database-design-and-relationships)
7. [API Endpoints](#api-endpoints)
8. [Authentication and Authorization](#authentication-and-authorization)
9. [Feed Generation Architecture](#feed-generation-architecture)
10. [Caching and Asynchronous Processing](#caching-and-asynchronous-processing)
11. [PostgreSQL Scaling, Connection Pooling, and Read Replicas](#postgresql-scaling-connection-pooling-and-read-replicas)
12. [Project Directory Structure](#project-directory-structure)
13. [Docker Setup and Execution Commands](#docker-setup-and-execution-commands)
14. [Configuration Notes](#configuration-notes)
15. [Testing](#testing)
16. [Future Improvements and Planned Work](#future-improvements-and-planned-work)

---

## Project Overview

InkStack implements the core backend workflows of a Medium-inspired publishing platform: user registration and profile management, draft creation and publishing lifecycles, tag filtering and search, article comments, claps, user follow relationships, and global and personalized following feeds.

Each architectural layer was introduced and verified in an isolated phase so that ORM query behavior, cache invalidation, asynchronous event delivery, and replica read-routing can be independently inspected and tested.

---

## Key Features

- **JWT Authentication & Token Blacklisting:** User registration, access/refresh token issuance, and refresh token blacklisting using `djangorestframework-simplejwt` and a custom user model (`CustomUser`) in the `account` app.
- **Draft & Publishing Lifecycle:** Private draft isolation (`404` for non-authors), unique slug generation with collision handling, explicit publish and unpublish actions, and preservation of original `published_at` timestamps across edits.
- **Social Graph & Engagement:** User follow/unfollow relationships, follower and following lists, article claps with aggregate clap counts, and article comments with author-only edit and delete permissions.
- **Deterministic Cursor & Page-Number Pagination:** Cursor pagination (`-published_at, -id`) on article listings and feeds to prevent offset drift on duplicate timestamps, paired with page-number pagination (`count`, `next`, `previous`, `results`) on comment and follower/following endpoints.
- **N+1 & Join Multiplication Prevention:** Constant query counts on list endpoints using correlated scalar subqueries for claps and comments alongside `select_related` and `prefetch_related`.
- **Resilient Redis Cache-Aside:** Generation-keyed caching for public endpoints and personalized following feeds, post-commit invalidation via `transaction.on_commit`, and fail-open fallback to PostgreSQL when Redis is unreachable.
- **Hybrid Feed Generation:** Fan-out-on-write into materialized `FeedEntry` records for standard authors combined with read-time query merging for high-follower authors, supported by a `backfill_feeds` management command.
- **Transactional Outbox & Idempotent Workers:** Atomic `OutboxEvent` persistence inside database transactions, outbox dispatching via `dispatch_outbox`, `ProcessedEvent` deduplication in Celery tasks, and `cleanup_outbox_retention` maintenance.
- **Primary/Replica PostgreSQL & PgBouncer Pooling:** Streaming physical replication, dedicated primary and replica PgBouncer instances running in transaction pooling mode, and explicit replica read-routing with automatic fallback to primary on connection errors.

---

## Technology Stack

| Layer | Technology |
| :--- | :--- |
| **Language & Package Manager** | Python 3.12, `uv` |
| **Web Framework & Server** | Django, Django REST Framework (class-based `APIView` endpoints), Gunicorn |
| **Authentication** | `djangorestframework-simplejwt` (including `token_blacklist`) |
| **Primary & Replica Databases** | PostgreSQL (Primary + Streaming Physical Read Replica) |
| **Connection Pooling** | PgBouncer (`transaction` pooling mode) |
| **Caching & Message Broker** | Redis |
| **Asynchronous Task Execution** | Celery |
| **Container Orchestration** | Docker & Docker Compose |

---

## Architecture Overview

InkStack runs as a containerized multi-service stack orchestrated by Docker Compose. Incoming HTTP requests are handled by Gunicorn running the Django REST Framework API. Eligible public read endpoints route explicitly through the replica PgBouncer pool to the PostgreSQL read replica (falling back to the primary database on connection errors), while all writes and consistency-sensitive reads route through the primary PgBouncer pool to the PostgreSQL primary.

Redis serves both as the distributed cache store and as the message broker for Celery. Domain events (such as article publication and follow events) are persisted atomically in an `OutboxEvent` table on the primary database, dispatched to Celery via Redis, and processed idempotently by background workers.

```mermaid
flowchart LR
    Client["API Client"] --> Web["Django / DRF API\n(Gunicorn)"]

    Web -->|"Cache Read / Write\n(Fail-Open)"| Redis["Redis\n(Cache & Celery Broker)"]
    Web -->|"Writes & Primary Reads"| PgBPrimary["PgBouncer Primary\n(Transaction Pooling)"]
    Web -->|"Eligible Public Reads\n(Fallback to Primary)"| PgBReplica["PgBouncer Replica\n(Transaction Pooling)"]

    PgBPrimary --> DBPrimary[("PostgreSQL\nPrimary")]
    PgBReplica --> DBReplica[("PostgreSQL\nRead Replica")]
    DBPrimary -->|"Streaming WAL\nReplication"| DBReplica

    DBPrimary --> Outbox["OutboxEvent Table"]
    Outbox --> Dispatcher["dispatch_outbox\nDispatcher"]
    Dispatcher -->|"Enqueue Tasks"| Redis
    Redis --> Worker["Celery Workers"]
    Worker -->|"Idempotent Writes\n(ProcessedEvent & FeedEntry)"| PgBPrimary
    Worker -->|"Bump Cache\nGenerations"| Redis
```

---

## Completed Development Phases (Phases 1–6)

| Phase | Focus Area | Completed Deliverables |
| :--- | :--- | :--- |
| **Phase 1** | Core Domain & REST API MVP | `CustomUser` and `UserProfile` models; `Article`, `Tag`, `Comment`, `Follow`, and `Clap` models; JWT auth with token blacklisting; draft/publish lifecycle; ownership permissions; class-based DRF `APIView` endpoints. |
| **Phase 2** | PostgreSQL Indexing, Query Tuning & Cursor Pagination | Composite B-tree indexes (`idx_article_status_pub_id`, `idx_article_auth_stat_pub_id`, `idx_comment_article_created_id`, and follow indexes); correlated scalar subqueries replacing join-multiplying aggregations; `select_related`/`prefetch_related`; cursor pagination (`-published_at, -id`) on article and feed endpoints. |
| **Phase 3** | Redis Cache-Aside & Generation Invalidation | Deterministic query parameter normalization; generation-based cache keys; `transaction.on_commit` invalidation hooks; per-user isolation on following feeds; strict exclusion of private drafts from cache; fail-open fallback to PostgreSQL during Redis outages. |
| **Phase 4** | Hybrid Feed Generation | Materialized `FeedEntry` model; fan-out-on-write for standard authors; read-time query merging for high-follower authors; `backfill_feeds` management command. |
| **Phase 5** | Transactional Outbox & Asynchronous Celery Processing | `OutboxEvent` and `ProcessedEvent` models; atomic outbox event recording on domain mutations; `dispatch_outbox` command with retry/failure tracking; idempotent Celery consumers; `cleanup_outbox_retention` management command. |
| **Phase 6** | PgBouncer Pooling, Streaming Replication & Replica Routing | PostgreSQL primary and physical streaming replica containers; primary and replica PgBouncer instances configured for transaction pooling; `PrimaryReplicaRouter` and `execute_with_replica_fallback`; `primary_only()` context manager; 51-test verification suite across multi-DB, PgBouncer, and cache layers. |

---

## Database Design and Relationships

### Domain & Infrastructure Models

- **`account.CustomUser` & `account.UserProfile`:** Custom user model extending `AbstractUser`, linked one-to-one with `UserProfile` (`bio` and profile metadata).
- **`articles.Article` & `articles.Tag`:** Articles reference `author` (`CustomUser`), maintain a many-to-many relationship with `Tag`, track `status` (`DRAFT` or `PUBLISHED`), enforce unique slugs, and store `published_at`.
- **`comments.Comment`:** Associates `author` (`CustomUser`) and `article` (`Article`) with `content` and `created_at`.
- **`social.Follow`:** Directed follow relationship between two `CustomUser` instances (`follower`, `following`).
- **`social.Clap`:** Tracks user claps (`count`) per `user` and `article`.
- **`articles.FeedEntry`:** Materialized timeline entries mapping recipient users to published articles for fan-out-on-write delivery.
- **`articles.OutboxEvent` & `articles.ProcessedEvent`:** Transactional outbox records (`event_type`, `aggregate_type`, `aggregate_id`, `payload`, `status`, `published_at`) and consumer deduplication records (`event_id`, `consumer_name`, `processed_at`).

### Composite Indexes

- `idx_article_status_pub_id` on `Article(status, published_at, id)`
- `idx_article_auth_stat_pub_id` on `Article(author, status, published_at, id)`
- `idx_comment_article_created_id` on `Comment(article, created_at, id)`
- Composite follower/following indexes on `Follow`

---

## API Endpoints

All custom endpoints are implemented as DRF class-based `APIView` classes alongside built-in `SimpleJWT` views under `/api/`.

### Authentication & Profiles (`account`)

| HTTP Method | URL Pattern Name | Description | Auth Required |
| :--- | :--- | :--- | :--- |
| `POST` | `user-register` | Register a new `CustomUser` account and initialize `UserProfile`. | No |
| `POST` | `token_obtain_pair` | Obtain JWT access and refresh tokens (`SimpleJWT`). | No |
| `POST` | `token_refresh` | Refresh an access token using a valid refresh token (`SimpleJWT`). | No |
| `POST` | `token_blacklist` | Blacklist a refresh token (`SimpleJWT`). | Yes |
| `GET`, `PATCH` | `own-profile` | Retrieve or update the authenticated user's own profile. | Yes |
| `GET` | `public-profile` | Retrieve a user's public profile with `followers_count` and `following_count`. | No |
| `GET` | `user-articles` | List published articles authored by `<username>`. | No |

### Articles, Feeds & Tags (`articles`)

| HTTP Method | Path / URL Pattern Name | Description | Pagination | Auth Required |
| :--- | :--- | :--- | :--- | :--- |
| `GET`, `POST` | `/api/articles` (`article-list-create`) | List published articles (supports `tag`, `search`, and `author` filters) or create a draft article. | Cursor (`-published_at, -id`) | `GET`: No / `POST`: Yes |
| `GET`, `PATCH`, `DELETE` | `article-detail` | Retrieve a published article (or own draft), or update/delete as the author. | — | `GET`: Public for published / Author-only for drafts |
| `POST` | `article-publish` | Publish an author's draft article and record outbox events. | — | Yes (Author) |
| `POST` | `article-unpublish` | Unpublish a published article back to `DRAFT` and clear `published_at`. | — | Yes (Author) |
| `GET` | `/api/feed/global` (`global-feed`) | Public chronological feed of published articles. | Cursor (`-published_at, -id`) | No |
| `GET` | `/api/feed/following` (`following-feed`) | Personalized feed of published articles from followed authors. | Cursor (`-published_at, -id`) | Yes |
| `GET` | `tag-list` | List available tags. | — | No |
| `GET` | `tag-articles` | List published articles tagged with `<slug>`. | Cursor (`-published_at, -id`) | No |

### Comments & Social (`comments`, `social`)

| HTTP Method | URL Pattern Name | Description | Pagination | Auth Required |
| :--- | :--- | :--- | :--- | :--- |
| `GET`, `POST` | `article-comments` | List comments on a published article or post a new comment. | Page-number (`count` included) | `GET`: No / `POST`: Yes |
| `PATCH`, `DELETE` | `comment-detail` | Edit or delete a comment (comment author only). | — | Yes (Author) |
| `POST` | `article-clap` | Add claps (`count`) to a published article. | — | Yes |
| `POST`, `DELETE` | `user-follow` | Follow or unfollow `<username>`. | — | Yes |
| `GET` | `user-followers` | List followers of `<username>`. | Page-number (`count` included) | No |
| `GET` | `user-following` | List accounts followed by `<username>`. | Page-number (`count` included) | No |

---

## Authentication and Authorization

- **Token Mechanism:** Stateless JWT authentication via `djangorestframework-simplejwt` (`token_obtain_pair`, `token_refresh`, `token_blacklist`).
- **Draft Privacy:** Draft articles are never visible in public feeds, public article listings, or public tag endpoints, and return `404 Not Found` to unauthenticated users and non-author authenticated users.
- **Object Ownership:** Only the article's author can edit, publish, unpublish, or delete an article (`403 Forbidden` otherwise). Only a comment's author can edit or delete that comment (`403 Forbidden` otherwise).
- **Consistency-Sensitive Reads:** Authenticated endpoints such as `following-feed` and author draft views read from the primary database to guarantee read-after-write consistency.

---

## Feed Generation Architecture

InkStack uses a **hybrid feed generation model** to balance low read latency for typical users with write amplification protection for high-follower accounts:

1. **Fan-Out-on-Write (Standard Authors):** When an author below the high-follower threshold publishes an article, an outbox event triggers asynchronous Celery workers to insert `FeedEntry` rows for each follower.
2. **Read-Time Query Merging (High-Follower Authors):** Authors exceeding the high-follower threshold skip fan-out writes; instead, `GET /api/feed/following` merges the user's materialized `FeedEntry` rows with a direct query against published articles from followed high-follower authors, ordered deterministically by `-published_at, -id`.
3. **Backfill Support:** The `backfill_feeds` management command populates `FeedEntry` records from existing follow relationships and published articles.

```mermaid
flowchart TD
    Publish["Article Published\n(Primary DB)"] --> Outbox["OutboxEvent Created\n(article.published)"]
    Outbox --> Celery["Celery Feed Worker"]
    Celery --> Check{"Author Follower Count\nExceeds Threshold?"}

    Check -->|"No (Standard Author)"| FanOut["Fan-Out-on-Write:\nInsert FeedEntry rows\nfor followers"]
    Check -->|"Yes (High-Follower Author)"| SkipFanOut["Skip Fan-Out Writes\n(Avoid Write Amplification)"]

    FeedReq["GET /api/feed/following"] --> Merge["Merge Materialized FeedEntry Rows\n+ Live Query of Followed High-Follower Authors"]
    FanOut --> Merge
    SkipFanOut --> Merge
    Merge --> Response["Cursor-Paginated Response\n(-published_at, -id)"]
```

---

## Caching and Asynchronous Processing

### Redis Cache-Aside & Generation Invalidation

- **Generation-Based Keys:** Public endpoints (`global-feed`, `article-list-create`, `article-detail`, `public-profile`, `user-articles`, `tag-list`, `tag-articles`, `article-comments`) and user-scoped `following-feed` responses are cached in Redis using normalized query parameters and monotonic generation counters (e.g., `gen:feed:global`, `gen:articles:public`, `gen:feed:following:user:<id>`).
- **Transactional Invalidation:** Cache generation bumps and key deletions execute inside `transaction.on_commit` callbacks so rolled-back database transactions never invalidate or poison cache state.
- **Draft Safety & Fail-Open Resilience:** Authenticated draft responses are never written to Redis. If Redis raises a `ConnectionError`, read and invalidation helpers catch the error, log a warning, and fail open directly to PostgreSQL without failing the API request.

### Transactional Outbox & Idempotent Workers

Domain mutations (publishing an article, following a user) persist an `OutboxEvent` row in the same database transaction as the business write. The `dispatch_outbox` command publishes pending events to Celery over Redis with retry tracking, while workers record `event_id` + `consumer_name` in `ProcessedEvent` to guarantee idempotent execution on duplicate deliveries. Old published outbox records and processed event markers are pruned via `cleanup_outbox_retention`.

```mermaid
sequenceDiagram
    participant API as Django API
    participant DB as PostgreSQL Primary
    participant Disp as dispatch_outbox
    participant Redis as Redis Broker
    participant Worker as Celery Worker

    API->>DB: BEGIN TRANSACTION
    API->>DB: Write domain change (e.g., Article / Follow)
    API->>DB: Insert OutboxEvent (status=PENDING)
    API->>DB: COMMIT TRANSACTION

    Disp->>DB: Poll PENDING OutboxEvent rows
    Disp->>Redis: Publish Celery task
    Disp->>DB: Mark OutboxEvent PUBLISHED

    Redis->>Worker: Deliver task (event_id)
    Worker->>DB: Check ProcessedEvent (event_id, consumer_name)
    alt Not Yet Processed
        Worker->>DB: Execute side effect (e.g., FeedEntry fan-out)
        Worker->>DB: Insert ProcessedEvent
        Worker->>Redis: Bump cache generation key
    else Duplicate Delivery
        Worker-->>Worker: Skip idempotently
    end
```

---

## PostgreSQL Scaling, Connection Pooling, and Read Replicas

InkStack separates write traffic and consistency-critical reads from high-volume public read traffic using PostgreSQL physical streaming replication and two PgBouncer pools:

- **PgBouncer Transaction Pooling:** Both `default` (primary) and `replica` database aliases connect through PgBouncer configured in `transaction` pooling mode (`DISCARD ALL` reset). In Django settings, `CONN_MAX_AGE = 0`, `DISABLE_SERVER_SIDE_CURSORS = True`, and `OPTIONS["prepare_threshold"] = None` are enforced for PgBouncer compatibility.
- **Explicit Read Routing & Fallback:** `PrimaryReplicaRouter` directs all migrations and ORM writes to `default` (`allow_migrate` returns `False` for `replica`). Eligible public read endpoints opt into replica reads via `execute_with_replica_fallback`, which queries `replica` first, immediately re-raises `Http404` and `ProgrammingError` without retrying, and automatically falls back to `default` (logging a warning) if a replica connection or `OperationalError` occurs.
- **Primary-Only Escape Hatch:** The `primary_only()` context manager forces `get_read_db_alias()` to resolve to `default` whenever strict primary consistency is required.

```mermaid
flowchart TB
    App["Django / DRF Views"] --> Router{"Read / Write Routing"}

    Router -->|"ORM Writes, Migrations,\nAuth & Following Feed,\nprimary_only()"| PrimaryHelper["default alias"]
    Router -->|"Eligible Public Reads\n(execute_with_replica_fallback)"| ReplicaHelper["replica alias"]

    ReplicaHelper -.->|"On OperationalError /\nConnection Failure"| PrimaryHelper
    ReplicaHelper -->|"Http404 / ProgrammingError\n(Re-raised Immediately)"| App

    PrimaryHelper --> PgBP["PgBouncer Primary\n(transaction mode)"]
    ReplicaHelper --> PgBR["PgBouncer Replica\n(transaction mode)"]

    PgBP --> DB1[("PostgreSQL Primary\n(Read / Write)")]
    PgBR --> DB2[("PostgreSQL Replica\n(Hot Standby Read-Only)")]
    DB1 -->|"Streaming Replication"| DB2
```

---

## Project Directory Structure

```text
inkstack-api/
├── docker-compose.yml
├── Dockerfile
├── pyproject.toml
├── uv.lock
├── pgbouncer/
│   ├── pgbouncer-primary.ini
│   ├── pgbouncer-replica.ini
│   └── userlist.txt
└── inkstack/
    ├── manage.py
    ├── inkstack/
    │   ├── settings.py
    │   ├── urls.py
    │   ├── wsgi.py
    │   ├── celery.py
    │   ├── cache.py
    │   ├── db_routing.py
    │   └── test_cache.py
    ├── account/
    │   ├── models.py
    │   ├── serializers.py
    │   ├── views.py
    │   ├── urls.py
    │   └── tests.py
    ├── articles/
    │   ├── models.py
    │   ├── serializers.py
    │   ├── views.py
    │   ├── urls.py
    │   ├── tasks.py
    │   ├── management/
    │   │   └── commands/
    │   │       ├── backfill_feeds.py
    │   │       ├── dispatch_outbox.py
    │   │       └── cleanup_outbox_retention.py
    │   ├── tests.py
    │   ├── test_phase4_feeds.py
    │   ├── test_phase5_async.py
    │   └── test_phase6_db_scaling.py
    ├── comments/
    │   ├── models.py
    │   ├── serializers.py
    │   ├── views.py
    │   ├── urls.py
    │   └── tests.py
    └── social/
        ├── models.py
        ├── serializers.py
        ├── views.py
        ├── urls.py
        └── tests.py
```

---

## Docker Setup and Execution Commands

### Start the Full Stack

```bash
docker compose up -d --build
```

### Apply Database Migrations (Primary Only)

```bash
docker compose exec web uv run --no-sync python manage.py migrate
```

### Run Operational Management Commands

```bash
# Backfill materialized FeedEntry rows from existing follows and published articles
docker compose exec web uv run --no-sync python manage.py backfill_feeds

# Dispatch pending OutboxEvent rows to Celery
docker compose exec web uv run --no-sync python manage.py dispatch_outbox

# Clean up old published outbox events and processed event markers
docker compose exec web uv run --no-sync python manage.py cleanup_outbox_retention
```

### Verify Streaming Replication Status

```bash
docker compose exec db psql -U inkstack -d inkstack -c "SELECT client_addr, state, sync_state, replay_lag FROM pg_stat_replication;"
```

---

## Configuration Notes

- **No `.env` File:** Application, database, PgBouncer, Redis, and Celery settings are configured directly in `inkstack/inkstack/settings.py`, `docker-compose.yml`, and `pgbouncer/*.ini` without relying on `.env` files.
- **PgBouncer Compatibility:** Both `default` and `replica` database configurations in `settings.py` set `CONN_MAX_AGE = 0`, `DISABLE_SERVER_SIDE_CURSORS = True`, and `OPTIONS = {"prepare_threshold": None}` to operate safely with PgBouncer transaction pooling.
- **Test Database Mirroring:** `DATABASES["replica"]` defines `"TEST": {"MIRROR": "default"}` so Django's test runner mirrors the primary test database (`test_inkstack`) for replica read assertions, while `pgbouncer-primary.ini` and `pgbouncer-replica.ini` expose `test_inkstack` mappings.

---

## Testing

The test suite comprises **51 tests** spanning authentication, permissions, pagination, query count assertions, Redis caching, hybrid feed fan-out, outbox dispatching, and replica routing/failover:

- `account/tests.py` — Registration, password hashing, JWT obtain/refresh/blacklist lifecycle, public profile counts, and pagination.
- `articles/tests.py` — Draft privacy, unique slug generation, publish/unpublish lifecycle, cursor pagination under duplicate timestamps, page-size bounds, and subquery aggregation query counts.
- `articles/test_phase4_feeds.py` — Hybrid fan-out-on-write, high-follower read-time merging, and `backfill_feeds`.
- `articles/test_phase5_async.py` — Transactional outbox recording, `dispatch_outbox` retries/failures, `ProcessedEvent` idempotency, and `cleanup_outbox_retention`.
- `articles/test_phase6_db_scaling.py` — PgBouncer settings, `PrimaryReplicaRouter` migration/write rules, replica routing across public endpoints, `primary_only()` overrides, and automatic fallback on `OperationalError`.
- `comments/tests.py` & `social/tests.py` — Comment permissions, follow/clap workflows, and N+1 prevention.
- `inkstack/test_cache.py` — Cache hit/miss behavior, generation key isolation, post-commit invalidation, and Redis outage fail-open behavior.

Run the complete test suite inside the `web` container:

```bash
docker compose exec web uv run --no-sync python manage.py test --keepdb
```

---

## Future Improvements and Planned Work

The following items represent planned next-stage work beyond Phase 6 and are **not** yet implemented:

- **Phase 7 — Application-Level Database Sharding & Distributed IDs:** Horizontal write scaling across multiple PostgreSQL shards, shard routing keys, and distributed unique ID generation (such as Snowflake-style identifiers).
- **Load Testing & Latency Profiling:** Concurrent stress testing (e.g., with Locust) to benchmark p95/p99 latency and throughput across PgBouncer, Redis cache hits/misses, and read replicas.