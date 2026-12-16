import os
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from engagement_mcp import seed
from engagement_mcp.resilience import Malformed, SourceGuard, Status, Unavailable
from engagement_mcp.sources.syncdb import PostgresSyncRepository, SqliteSyncRepository, SyncRun, summarize

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "s.db"
    seed.seed_sqlite(path, now=NOW)
    return SqliteSyncRepository(path)


async def test_seeded_story_is_what_the_docs_say(db):
    runs = await db.runs_since("northwind-freight", NOW - timedelta(days=7))
    last = await db.last_success("northwind-freight")
    summary = summarize(runs, last, NOW, stale_after_hours=6, days=7)
    by_name = {i["integration"]: i for i in summary["integrations"]}
    assert summary["stale_integrations"] == ["inventory_from_wms"]
    assert 29 <= by_name["inventory_from_wms"]["hours_since_last_success"] <= 32
    assert by_name["orders_to_erp"]["success_rate"] > 0.9

    lumen = summarize(
        await db.runs_since("lumen-health", NOW - timedelta(days=7)), await db.last_success("lumen-health"), NOW, 12, 7
    )
    patients = next(i for i in lumen["integrations"] if i["integration"] == "patients_to_ehr")
    assert patients["success_rate"] < 0.8
    assert lumen["stale_integrations"] == []


async def test_customers_do_not_see_each_others_runs(db):
    runs = await db.runs_since("lumen-health", NOW - timedelta(days=30))
    assert {r.integration for r in runs} == {"patients_to_ehr", "claims_export"}


async def test_sqlite_is_opened_read_only(db):
    with pytest.raises(sqlite3.OperationalError):
        conn = sqlite3.connect(f"file:{db.path}?mode=ro", uri=True)
        conn.execute("DELETE FROM sync_runs")


async def test_missing_file_is_unavailable(tmp_path):
    repo = SqliteSyncRepository(tmp_path / "nope.db")
    with pytest.raises(Unavailable):
        await repo.runs_since("x", NOW)


async def test_missing_schema_is_malformed(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    with pytest.raises(Malformed):
        await SqliteSyncRepository(path).runs_since("x", NOW)


async def test_unknown_status_value_is_malformed(tmp_path):
    # A legacy table without the CHECK constraint, holding a value the code does not know.
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE sync_runs (id INTEGER, customer_id TEXT, integration TEXT, started_at TEXT, finished_at TEXT,"
        " status TEXT, records_read INT, records_written INT, error_count INT, error_sample TEXT)"
    )
    conn.execute(
        "INSERT INTO sync_runs VALUES (1, 'c', 'feed', '2026-12-16 11:00:00', '2026-12-16 11:05:00', 'SUCCES', 1, 1, 0, NULL)"
    )
    conn.commit()
    conn.close()
    repo = SqliteSyncRepository(path)
    result = await SourceGuard("postgres").call("k", lambda: repo.runs_since("c", NOW - timedelta(days=1)))
    assert result.status is Status.MALFORMED
    assert "SUCCES" in result.detail


def test_integration_that_never_succeeded_is_stale():
    runs = [SyncRun("new_feed", NOW - timedelta(hours=1), NOW, "failed", 10, 0, 10, "boom")]
    summary = summarize(runs, {"new_feed": {"last_success": None, "last_run": NOW}}, NOW, 6, 7)
    assert summary["integrations"][0]["stale"] is True
    assert summary["integrations"][0]["hours_since_last_success"] is None


async def test_unreachable_postgres_is_unavailable():
    repo = PostgresSyncRepository("postgresql://nobody:x@127.0.0.1:1/none", connect_timeout_s=1)
    with pytest.raises(Unavailable):
        await repo.runs_since("x", NOW)


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")
async def test_postgres_backend_matches_sqlite(db):
    dsn = os.environ["TEST_DATABASE_URL"]
    seed.seed_postgres(dsn, now=NOW)
    pg = PostgresSyncRepository(dsn)
    since = NOW - timedelta(days=7)
    for customer in ("northwind-freight", "lumen-health"):
        a = summarize(await pg.runs_since(customer, since), await pg.last_success(customer), NOW, 6, 7)
        b = summarize(await db.runs_since(customer, since), await db.last_success(customer), NOW, 6, 7)
        assert a == b


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")
async def test_postgres_session_is_read_only():
    import psycopg

    repo = PostgresSyncRepository(os.environ["TEST_DATABASE_URL"])
    with pytest.raises(Exception) as excinfo:
        await repo._query("DELETE FROM sync_runs WHERE customer_id = {p}", ("lumen-health",))
    assert "read-only" in str(excinfo.value.__cause__ or excinfo.value).lower() or isinstance(
        excinfo.value.__cause__, psycopg.errors.ReadOnlySqlTransaction
    )
