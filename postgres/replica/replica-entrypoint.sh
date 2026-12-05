#!/usr/bin/env bash
set -euo pipefail

export PGDATA="${PGDATA:-/var/lib/postgresql/data}"
PRIMARY_HOST="${PRIMARY_HOST:-db}"
PRIMARY_PORT="${PRIMARY_PORT:-5432}"
REPLICATOR_USER="${REPLICATOR_USER:-replicator}"
REPLICATOR_PASSWORD="${REPLICATOR_PASSWORD:-replicator_password}"

mkdir -p "$PGDATA"
chown -R postgres:postgres "$PGDATA"
chmod 0700 "$PGDATA"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
    echo "Initializing PostgreSQL streaming replica from ${PRIMARY_HOST}:${PRIMARY_PORT}..."
    until PGPASSWORD="$REPLICATOR_PASSWORD" pg_isready -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U "$REPLICATOR_USER" >/dev/null 2>&1; do
        echo "Waiting for primary PostgreSQL at ${PRIMARY_HOST}:${PRIMARY_PORT}..."
        sleep 2
    done

    gosu postgres rm -rf "${PGDATA:?}"/*
    PGPASSWORD="$REPLICATOR_PASSWORD" gosu postgres pg_basebackup \
        -h "$PRIMARY_HOST" \
        -p "$PRIMARY_PORT" \
        -U "$REPLICATOR_USER" \
        -D "$PGDATA" \
        -Fp \
        -Xs \
        -P \
        -R

    cat >> "$PGDATA/postgresql.auto.conf" <<EOF
hot_standby = on
hot_standby_feedback = on
wal_receiver_status_interval = 5s
max_connections = 100
EOF
    chmod 0700 "$PGDATA"
    chown -R postgres:postgres "$PGDATA"
    echo "Replica base backup complete."
else
    echo "Existing replica PGDATA detected; preserving data volume and resuming streaming replication."
fi

exec gosu postgres postgres \
    -c hot_standby=on \
    -c hot_standby_feedback=on \
    -c max_connections=100