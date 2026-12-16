"""The fixed fault-injection test set reported in the README Results section.

Each scenario breaks one source in one way and calls engagement_status as a
lead (who can see all three sources). The call must return, the broken source
must carry the right status, and the other two must still answer.
"""

import time

import pytest

from engagement_mcp.access import AccessPolicy
from engagement_mcp.config import Settings

from .conftest import set_fault

LEAD = AccessPolicy.from_yaml(Settings().access_config).for_user("georgia")
SOURCES = ("github", "notion", "postgres")

SCENARIOS = [
    ("github", "down", "unavailable"),
    ("github", "slow", "timeout"),
    ("github", "rate_limited", "rate_limited"),
    ("github", "malformed", "malformed"),
    ("github", "server_error", "unavailable"),
    ("github", "auth_failed", "auth_failed"),
    ("notion", "down", "unavailable"),
    ("notion", "slow", "timeout"),
    ("notion", "rate_limited", "rate_limited"),
    ("notion", "malformed", "malformed"),
    ("notion", "server_error", "unavailable"),
    ("notion", "auth_failed", "auth_failed"),
    ("postgres", "down", "unavailable"),
    ("postgres", "slow", "timeout"),
    ("postgres", "malformed", "malformed"),
    ("postgres", "auth_failed", "auth_failed"),
]


@pytest.mark.parametrize("source,mode,expected", SCENARIOS, ids=[f"{s}-{m}" for s, m, _ in SCENARIOS])
async def test_one_source_broken_others_answer(service_factory, source, mode, expected):
    svc = service_factory(faults={source: mode})
    started = time.monotonic()
    out = await svc.engagement_status(LEAD, "northwind-freight")
    elapsed = time.monotonic() - started

    assert out["sources"][source] == expected
    assert out["complete"] is False
    assert out[source]["data"] is None
    for other in SOURCES:
        if other != source:
            assert out["sources"][other] == "ok", out[other]
            assert out[other]["data"] is not None
    assert any(n.startswith(f"{source} is {expected}") for n in out["notes"])
    assert elapsed < 1.5  # bounded by the per-source deadline, not by the slow source


@pytest.mark.parametrize("source", SOURCES)
async def test_failure_after_success_serves_stale_cache_with_label(service_factory, clock, source):
    svc = service_factory()
    first = await svc.engagement_status(LEAD, "northwind-freight")
    assert first["sources"][source] == "ok"

    clock.advance(300)
    set_fault(svc, source, "down")
    out = await svc.engagement_status(LEAD, "northwind-freight")
    assert out["sources"][source] == "unavailable"
    assert out[source]["served_from"] == "last_known_good_cache"
    assert out[source]["stale_as_of"] == first["generated_at"]
    assert out[source]["data"] == first[source]["data"]
    assert any("cached" in n and source in n for n in out["notes"])


async def test_stale_cache_is_not_served_after_ttl(service_factory, clock):
    svc = service_factory()
    await svc.engagement_status(LEAD, "northwind-freight")
    clock.advance(601)
    set_fault(svc, "github", "down")
    out = await svc.engagement_status(LEAD, "northwind-freight")
    assert out["github"]["data"] is None


async def test_all_sources_down_still_returns(service_factory):
    svc = service_factory(faults={"github": "down", "notion": "down", "postgres": "down"})
    out = await svc.engagement_status(LEAD, "northwind-freight")
    assert out["sources"] == {"github": "unavailable", "notion": "unavailable", "postgres": "unavailable"}
    assert len(out["notes"]) == 3


async def test_breaker_opens_and_short_circuits(service_factory):
    svc = service_factory(faults={"github": "malformed"})
    for _ in range(3):
        await svc.engagement_status(LEAD, "northwind-freight")
    out = await svc.engagement_status(LEAD, "northwind-freight")
    assert out["sources"]["github"] == "circuit_open"
    assert "retry_at" in out["github"]
    assert out["sources"]["notion"] == "ok"


async def test_rate_limited_github_is_not_called_again(service_factory):
    svc = service_factory(faults={"github": "rate_limited"})
    await svc.engagement_status(LEAD, "northwind-freight")
    set_fault(svc, "github", None)  # GitHub would answer now, but the reset time has not passed
    out = await svc.engagement_status(LEAD, "northwind-freight")
    assert out["sources"]["github"] == "rate_limited"
    assert "retry_at" in out["github"]


async def test_open_risks_reports_unknown_for_a_down_source(service_factory):
    svc = service_factory(faults={"github": "down"})
    out = await svc.open_risks(LEAD, "northwind-freight")
    unknown = [r for r in out["risks"] if r["severity"] == "unknown"]
    assert unknown and unknown[0]["source"] == "github"
    assert "unknown, not absent" in unknown[0]["risk"]
    # The other sources' risks are still there.
    assert {r["source"] for r in out["risks"] if r["severity"] != "unknown"} == {"notion", "postgres"}


async def test_open_risks_marks_risks_from_stale_data(service_factory, clock):
    svc = service_factory()
    await svc.open_risks(LEAD, "northwind-freight")
    clock.advance(60)
    set_fault(svc, "github", "down")
    out = await svc.open_risks(LEAD, "northwind-freight")
    gh_risks = [r for r in out["risks"] if r["source"] == "github"]
    assert gh_risks and all(r["from_stale_data"] for r in gh_risks)


async def test_healthy_run_finds_the_seeded_risks(service_factory):
    svc = service_factory()
    out = await svc.open_risks(LEAD, "northwind-freight")
    assert out["complete"] is True
    texts = " ".join(r["risk"] for r in out["risks"])
    assert "Latest CI run on main concluded failure" in texts
    assert "Open blocker issue #41" in texts
    assert "inventory_from_wms is stale" in texts
    assert "Decision overdue since 2026-12-05" in texts
