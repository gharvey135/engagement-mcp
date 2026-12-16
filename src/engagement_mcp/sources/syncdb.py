"""Sync-run history: the integration's own record of what it moved and what failed.

One repository interface, two backends:

* PostgresSyncRepository - the real deployment. Connects with a read-only role
  and also sets default_transaction_read_only, so a bug here cannot write.
* SqliteSyncRepository - local demo and tests. Opens the file read-only.

Both run the same SQL; the summary maths happens in Python so the two
backends cannot drift apart.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from engagement_mcp.resilience import AuthFailed, Malformed, NotConfigured, SourceError, Unavailable
from engagement_mcp.sanitize import clean_text

RUNS_SQL = """
SELECT integration, started_at, finished_at, status, records_read, records_written, error_count, error_sample
FROM sync_runs
WHERE customer_id = {p} AND started_at >= {p}
ORDER BY started_at DESC
LIMIT 5000
"""

LAST_SUCCESS_SQL = """
SELECT integration,
       MAX(CASE WHEN status = 'success' THEN finished_at END) AS last_success,
       MAX(started_at) AS last_run
FROM sync_runs
WHERE customer_id = {p}
GROUP BY integration
"""

VALID_STATUSES = {"success", "partial", "failed", "running"}


@dataclass
class SyncRun:
    integration: str
    started_at: datetime
    finished_at: datetime | None
    status: str
    records_read: int
    records_written: int
    error_count: int
    error_sample: str | None


def _ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise Malformed(f"sync_runs has an unparseable timestamp: {value!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _row_to_run(row: tuple[Any, ...]) -> SyncRun:
    integration, started, finished, status, read, written, errors, sample = row
    if status not in VALID_STATUSES:
        raise Malformed(f"sync_runs has an unknown status: {status!r}")
    started_at = _ts(started)
    if started_at is None:
        raise Malformed("sync_runs row has no started_at")
    return SyncRun(
        integration=str(integration),
        started_at=started_at,
        finished_at=_ts(finished),
        status=status,
        records_read=int(read or 0),
        records_written=int(written or 0),
        error_count=int(errors or 0),
        error_sample=sample,
    )


class SyncRepository(Protocol):
    backend: str

    async def runs_since(self, customer_id: str, since: datetime) -> list[SyncRun]: ...

    async def last_success(self, customer_id: str) -> dict[str, dict[str, datetime | None]]: ...


class SqliteSyncRepository:
    backend = "sqlite"

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _query(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        if not self.path.exists():
            raise Unavailable(f"SQLite file {self.path} does not exist")
        try:
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=2.0)
            try:
                return conn.execute(sql.format(p="?"), params).fetchall()
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            if "no such table" in str(exc):
                raise Malformed(f"sync database schema is missing: {exc}") from exc
            raise Unavailable(f"SQLite error: {exc}") from exc

    async def runs_since(self, customer_id: str, since: datetime) -> list[SyncRun]:
        since_text = since.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        rows = await asyncio.to_thread(self._query, RUNS_SQL, (customer_id, since_text))
        return [_row_to_run(r) for r in rows]

    async def last_success(self, customer_id: str) -> dict[str, dict[str, datetime | None]]:
        rows = await asyncio.to_thread(self._query, LAST_SUCCESS_SQL, (customer_id,))
        return {r[0]: {"last_success": _ts(r[1]), "last_run": _ts(r[2])} for r in rows}


class PostgresSyncRepository:
    backend = "postgres"

    def __init__(self, dsn: str, connect_timeout_s: int = 3, statement_timeout_ms: int = 3000):
        self.dsn = dsn
        self.connect_timeout_s = connect_timeout_s
        self.statement_timeout_ms = statement_timeout_ms

    async def _query(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        try:
            import psycopg
            from psycopg import errors as pg_errors
        except ImportError as exc:  # pragma: no cover - psycopg is a declared dependency
            raise NotConfigured("psycopg is not installed") from exc
        options = f"-c statement_timeout={self.statement_timeout_ms} -c default_transaction_read_only=on"
        try:
            async with await psycopg.AsyncConnection.connect(
                self.dsn, connect_timeout=self.connect_timeout_s, options=options, autocommit=True
            ) as conn:
                cur = await conn.execute(sql.format(p="%s"), params)
                return await cur.fetchall()
        except pg_errors.InsufficientPrivilege as exc:
            raise AuthFailed("read-only role lacks SELECT on sync_runs") from exc
        except pg_errors.UndefinedTable as exc:
            raise Malformed("sync database schema is missing (no sync_runs table)") from exc
        except pg_errors.QueryCanceled as exc:
            raise Unavailable("Postgres statement timeout") from exc
        except psycopg.OperationalError as exc:
            message = str(exc).lower()
            if "password authentication failed" in message or "role" in message and "does not exist" in message:
                raise AuthFailed("Postgres rejected the credentials in DATABASE_URL") from exc
            raise Unavailable("could not connect to Postgres") from exc
        except psycopg.Error as exc:
            raise SourceError(f"Postgres error: {type(exc).__name__}") from exc

    async def runs_since(self, customer_id: str, since: datetime) -> list[SyncRun]:
        rows = await self._query(RUNS_SQL, (customer_id, since))
        return [_row_to_run(r) for r in rows]

    async def last_success(self, customer_id: str) -> dict[str, dict[str, datetime | None]]:
        rows = await self._query(LAST_SUCCESS_SQL, (customer_id,))
        return {r[0]: {"last_success": _ts(r[1]), "last_run": _ts(r[2])} for r in rows}


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def summarize(
    runs: list[SyncRun],
    last: dict[str, dict[str, datetime | None]],
    now: datetime,
    stale_after_hours: float,
    days: int,
) -> dict[str, Any]:
    by_integration: dict[str, list[SyncRun]] = defaultdict(list)
    for run in runs:
        by_integration[run.integration].append(run)

    integrations = []
    for name in sorted(set(by_integration) | set(last)):
        items = by_integration.get(name, [])
        finished = [r for r in items if r.status != "running"]
        failed = [r for r in finished if r.status == "failed"]
        last_ok = last.get(name, {}).get("last_success")
        hours_since = None if last_ok is None else round((now - last_ok).total_seconds() / 3600, 1)
        stale = last_ok is None or hours_since is None or hours_since > stale_after_hours
        recent_failures = [
            {
                "started_at": _iso(r.started_at),
                "error_count": r.error_count,
                "error_sample": clean_text(r.error_sample, 200) if r.error_sample else None,
            }
            for r in failed[:3]
        ]
        integrations.append(
            {
                "integration": name,
                "runs": len(items),
                "succeeded": sum(1 for r in finished if r.status == "success"),
                "partial": sum(1 for r in finished if r.status == "partial"),
                "failed": len(failed),
                "success_rate": None
                if not finished
                else round(sum(1 for r in finished if r.status == "success") / len(finished), 3),
                "records_written": sum(r.records_written for r in items),
                "error_count": sum(r.error_count for r in items),
                "last_success": _iso(last_ok),
                "hours_since_last_success": hours_since,
                "stale": stale,
                "recent_failures": recent_failures,
            }
        )
    return {
        "window_days": days,
        "stale_after_hours": stale_after_hours,
        "integrations": integrations,
        "stale_integrations": [i["integration"] for i in integrations if i["stale"]],
    }
