import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from engagement_mcp.demo import fixture_root
from engagement_mcp.resilience import GuardPolicy, SourceGuard, Status
from engagement_mcp.sources.github import GitHubSource

from .conftest import Clock

REPO = "gharvey135/integration-patterns"
BASE = f"https://api.github.com/repos/{REPO}"
FIX = fixture_root() / "github" / "gharvey135__integration-patterns"


def fixture(name):
    return json.loads((FIX / name).read_text())


def ok(body, remaining="4999"):
    return httpx.Response(
        200, json=body, headers={"X-RateLimit-Remaining": remaining, "X-RateLimit-Reset": "1900000000"}
    )


@pytest.fixture
def clock():
    return Clock(1_800_000_000)


@pytest.fixture
def gh(clock):
    guard = SourceGuard(
        "github",
        GuardPolicy(timeout_s=1, deadline_s=2, retries=2, backoff_base_s=0.001, backoff_max_s=0.002),
        clock=clock,
    )
    src = GitHubSource.build("test-token", guard)
    src.clock = clock
    return src


def mock_all(router, **overrides):
    routes = {
        "issues": router.get(f"{BASE}/issues").mock(return_value=overrides.get("issues", ok(fixture("issues.json")))),
        "pulls": router.get(f"{BASE}/pulls").mock(return_value=overrides.get("pulls", ok(fixture("pulls.json")))),
        "runs": router.get(f"{BASE}/actions/runs").mock(
            return_value=overrides.get("runs", ok(fixture("actions_runs.json")))
        ),
        "releases": router.get(f"{BASE}/releases").mock(
            return_value=overrides.get("releases", ok(fixture("releases.json")))
        ),
    }
    return routes


@respx.mock
async def test_snapshot_parses_and_drops_prs_from_issue_list(gh):
    mock_all(respx)
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.OK
    data = result.data
    assert data["open_issue_count"] == 3  # 4 entries, one is a PR
    assert data["open_pr_count"] == 2
    assert data["latest_ci"]["conclusion"] == "failure"
    assert data["recent_releases"][0]["tag"] == "v1.8.0"


@respx.mock
async def test_token_sent_as_bearer_and_never_in_output(gh):
    routes = mock_all(respx)
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert routes["issues"].calls.last.request.headers["Authorization"] == "Bearer test-token"
    assert "test-token" not in json.dumps(result.to_dict())


@respx.mock
async def test_rate_limited_403_is_reported_with_reset_and_not_retried(gh, clock):
    limited = httpx.Response(
        403,
        json={"message": "API rate limit exceeded"},
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(clock.t) + 900)},
    )
    routes = mock_all(respx, issues=limited, pulls=limited, runs=limited, releases=limited)
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.RATE_LIMITED
    assert result.retry_at == clock.t + 900
    first_calls = routes["issues"].call_count
    assert first_calls == 1

    # Next call does not touch the network at all.
    again = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert again.status is Status.RATE_LIMITED
    assert routes["issues"].call_count == first_calls


@respx.mock
async def test_secondary_rate_limit_uses_retry_after(gh, clock):
    limited = httpx.Response(403, json={"message": "secondary rate limit"}, headers={"Retry-After": "60"})
    mock_all(respx, issues=limited)
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.RATE_LIMITED
    assert result.retry_at == clock.t + 60


@respx.mock
async def test_spent_budget_on_success_blocks_the_next_call(gh, clock):
    routes = mock_all(respx, issues=ok(fixture("issues.json"), remaining="0"))
    first = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert first.status is Status.OK
    second = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert second.status is Status.RATE_LIMITED
    assert second.stale_as_of is not None and second.data["open_issue_count"] == 3
    assert routes["pulls"].call_count == 1


@respx.mock
async def test_5xx_is_retried(gh):
    routes = mock_all(respx)
    routes["runs"].side_effect = [httpx.Response(502), httpx.Response(503), ok(fixture("actions_runs.json"))]
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.OK
    assert routes["runs"].call_count == 3


@respx.mock
async def test_connection_error_is_unavailable(gh):
    routes = mock_all(respx)
    routes["issues"].side_effect = httpx.ConnectError("refused")
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.UNAVAILABLE
    assert routes["issues"].call_count == 3


@respx.mock
async def test_non_json_body_is_malformed(gh):
    mock_all(respx, releases=httpx.Response(200, content=b"<html>proxy login</html>"))
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.MALFORMED


@respx.mock
async def test_wrong_shape_is_malformed(gh):
    mock_all(respx, issues=ok({"items": []}))
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.MALFORMED


@respx.mock
async def test_missing_fields_is_malformed(gh):
    mock_all(respx, pulls=ok([{"number": 1}]))
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.MALFORMED


@respx.mock
async def test_401_is_auth_failed(gh):
    mock_all(respx, issues=httpx.Response(401, json={"message": "Bad credentials"}))
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.AUTH_FAILED


@respx.mock
async def test_404_is_not_found(gh):
    mock_all(respx, issues=httpx.Response(404, json={"message": "Not Found"}))
    result = await gh.guard.call("s", lambda: gh.snapshot(REPO))
    assert result.status is Status.NOT_FOUND


@respx.mock
async def test_changes_since_filters_by_time(gh):
    routes = mock_all(respx)
    since = datetime(2026, 12, 13, tzinfo=UTC)
    data = await gh.changes_since(REPO, since)
    assert routes["issues"].calls.last.request.url.params["since"] == "2026-12-13T00:00:00Z"
    assert [p["number"] for p in data["prs_updated"]] == [44]
    assert data["releases"] == []
