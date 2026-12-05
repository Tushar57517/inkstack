#!/usr/bin/env bash
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    DO \$\$
    BEGIN
        IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'replicator') THEN
            CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD 'replicator_password';
        END IF;
    END
    \$\$;
EOSQL

cat >> "$PGDATA/pg_hba.conf" <<'EOF'
# Allow streaming replication from Docker internal network
host replication replicator 0.0.0.0/0 scram-sha-256
host replication replicator ::0/0 scram-sha-256
EOF