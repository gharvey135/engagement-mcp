-- Sync-run history. Portable between Postgres and SQLite.
-- Postgres: psql "$ADMIN_DATABASE_URL" -f schema.sql
CREATE TABLE IF NOT EXISTS customers (
    id           TEXT PRIMARY KEY,
    display_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id              BIGINT PRIMARY KEY,
    customer_id     TEXT NOT NULL REFERENCES customers(id),
    integration     TEXT NOT NULL,           -- e.g. orders_to_erp
    started_at      TIMESTAMPTZ NOT NULL,
    finished_at     TIMESTAMPTZ,             -- NULL while running
    status          TEXT NOT NULL CHECK (status IN ('success', 'partial', 'failed', 'running')),
    records_read    INTEGER NOT NULL DEFAULT 0,
    records_written INTEGER NOT NULL DEFAULT 0,
    error_count     INTEGER NOT NULL DEFAULT 0,
    error_sample    TEXT                      -- first error message, verbatim from the upstream system
);

CREATE INDEX IF NOT EXISTS sync_runs_customer_started ON sync_runs (customer_id, started_at DESC);
