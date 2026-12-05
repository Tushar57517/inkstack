import logging
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypeVar

from django.conf import settings
from django.db import DatabaseError, InterfaceError, OperationalError

from django.http import Http404

logger = logging.getLogger(__name__)

T = TypeVar("T")

PRIMARY_DB = "default"
REPLICA_DB = "replica"
VALID_DB_ALIASES = frozenset({PRIMARY_DB, REPLICA_DB})

_force_primary_ctx: ContextVar[bool] = ContextVar("inkstack_force_primary", default=False)

# PostgreSQL SQLSTATE prefixes/codes indicating connection or standby availability failure
_REPLICA_UNAVAILABLE_SQLSTATES = frozenset(
    {
        "57P01",  # admin_shutdown
        "57P02",  # crash_shutdown
        "57P03",  # cannot_connect_now (starting up / recovery)
        "53300",  # too_many_connections
        "25006",  # read_only_sql_transaction
    }
)


def is_primary_forced() -> bool:
    return _force_primary_ctx.get()


@contextmanager
def primary_only():
    """Force all reads within this context block onto the primary database."""
    token = _force_primary_ctx.set(True)
    try:
        yield
    finally:
        _force_primary_ctx.reset(token)


def get_read_db_alias() -> str:
    """Return 'replica' when enabled and not inside a primary_only() context."""
    if not getattr(settings, "REPLICA_READS_ENABLED", True):
        return PRIMARY_DB
    if is_primary_forced():
        return PRIMARY_DB
    if REPLICA_DB not in settings.DATABASES:
        return PRIMARY_DB
    return REPLICA_DB


def is_replica_connection_error(exc: BaseException) -> bool:
    """
    Return True ONLY when the exception represents a replica connection,
    pool timeout, or standby availability error—never a SQL/programming bug.
    """
    if isinstance(exc, InterfaceError):
        return True
    if not isinstance(exc, OperationalError):
        return False

    sqlstate = getattr(exc, "pgcode", None) or getattr(
        getattr(exc, "__cause__", None), "sqlstate", None
    )
    if isinstance(sqlstate, str):
        if sqlstate.startswith("08") or sqlstate in _REPLICA_UNAVAILABLE_SQLSTATES:
            return True
        # Syntax/column/table errors (42xxx) or data errors (22xxx) are bugs, not outages
        if sqlstate.startswith(("42", "22", "23")):
            return False

    msg = str(exc).lower()
    availability_markers = (
        "could not connect",
        "connection refused",
        "connection timed out",
        "timeout expired",
        "server closed the connection",
        "connection not open",
        "network is unreachable",
        "name or service not known",
        "no route to host",
        "cannot connect now",
        "the database system is starting up",
        "the database system is shutting down",
        "pgbouncer cannot connect to server",
        "query_wait_timeout",
        "client_idle_timeout",
        "server_login_retry",
    )
    return any(marker in msg for marker in availability_markers)


def execute_with_replica_fallback(
    fn: Callable[[str], T],
    *,
    operation: str,
) -> T:
    """
    Execute an eligible read callback against 'replica' with safe fallback
    to 'default' (primary) if and only if the replica is unavailable.
    """
    target_db = get_read_db_alias()
    if target_db == PRIMARY_DB:
        return fn(PRIMARY_DB)

    try:
        return fn(REPLICA_DB)
    except Http404:
        raise
    except DatabaseError as exc:
        if not is_replica_connection_error(exc):
            raise
        logger.warning(
            "Replica unavailable for operation=%s (%s: %s); falling back to primary.",
            operation,
            type(exc).__name__,
            exc,
        )
        return fn(PRIMARY_DB)


class PrimaryReplicaRouter:
    """
    Conservative database router:
    - All writes go strictly to 'default' (primary).
    - Unclassified reads stay on 'default' unless explicitly routed via
      execute_with_replica_fallback / .using('replica').
    - Migrations run exclusively on 'default'.
    """

    def db_for_read(self, model, **hints):
        return PRIMARY_DB

    def db_for_write(self, model, **hints):
        return PRIMARY_DB

    def allow_relation(self, obj1, obj2, **hints):
        db1 = getattr(obj1._state, "db", None)
        db2 = getattr(obj2._state, "db", None)
        if db1 in VALID_DB_ALIASES and db2 in VALID_DB_ALIASES:
            return True
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        return db == PRIMARY_DB