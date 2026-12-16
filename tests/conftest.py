from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from engagement_mcp import demo, seed
from engagement_mcp.access import AccessPolicy, AuditLog
from engagement_mcp.config import Settings
from engagement_mcp.resilience import GuardPolicy
from engagement_mcp.service import EngagementService

FAST = {
    name: GuardPolicy(
        timeout_s=0.2, deadline_s=0.6, retries=2, backoff_base_s=0.01, backoff_max_s=0.02, breaker_threshold=3
    )
    for name in ("github", "notion", "postgres")
}


class Clock:
    def __init__(self, start: float | None = None):
        self.t = start or time.time()

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(scope="session")
def demo_db(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("db") / "demo.db"
    seed.seed_sqlite(path, now=datetime.now(UTC))
    return path


@pytest.fixture
def policy() -> AccessPolicy:
    return AccessPolicy.from_yaml(Settings().access_config)


def make_service(demo_db: Path, clock=None, faults: dict[str, str] | None = None, **settings_kw) -> EngagementService:
    faults = faults or {}
    settings = Settings(demo=True, sqlite_path=str(demo_db), **settings_kw)
    transports = {
        "github": demo.GitHubFixtureTransport(faults.get("github")),
        "notion": demo.NotionFixtureTransport(faults.get("notion")),
    }
    svc = EngagementService.build(
        settings,
        policies=FAST,
        github_transport=transports["github"],
        notion_transport=transports["notion"],
        clock=clock or time.time,
    )
    svc.syncdb = demo.DemoSyncRepository(svc.syncdb, faults.get("postgres"))
    transports["postgres"] = svc.syncdb
    svc.fault_controls = transports  # tests flip .fault on these to break a source mid-test
    return svc


def set_fault(svc: EngagementService, source: str, mode: str | None) -> None:
    svc.fault_controls[source].fault = mode


@pytest.fixture
def service_factory(demo_db, clock):
    made = []

    def factory(faults: dict[str, str] | None = None, **kw) -> EngagementService:
        svc = make_service(demo_db, clock=clock, faults=faults, **kw)
        made.append(svc)
        return svc

    yield factory


class ListAudit(AuditLog):
    def __init__(self):
        super().__init__()
        self.records: list[dict] = []

    def write(self, **fields):
        self.records.append(fields)
        return fields
