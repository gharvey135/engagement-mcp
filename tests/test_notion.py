import json
from datetime import date

import httpx
import pytest
import respx

from engagement_mcp.demo import fixture_root
from engagement_mcp.resilience import GuardPolicy, SourceGuard, Status
from engagement_mcp.sources.notion import NotionSource, doc_kind

from .conftest import Clock

FIX = fixture_root() / "notion"
DECISIONS = "1a2b3c4d-0000-4000-8000-000000000001"


def blocks(page_id):
    return json.loads((FIX / "blocks" / f"{page_id}.json").read_text())


@pytest.fixture
def clock():
    return Clock(1_800_000_000)


@pytest.fixture
def notion(clock):
    guard = SourceGuard("notion", GuardPolicy(timeout_s=1, deadline_s=2, retries=1, backoff_base_s=0.001), clock=clock)
    src = NotionSource.build("secret_test", guard)
    src.clock = clock
    return src


def search_body():
    return json.loads((FIX / "search.json").read_text())


@respx.mock
async def test_customer_docs_finds_pages_and_overdue_decisions(notion):
    search = respx.post("https://api.notion.com/v1/search").mock(return_value=httpx.Response(200, json=search_body()))
    respx.get(f"https://api.notion.com/v1/blocks/{DECISIONS}/children").mock(
        return_value=httpx.Response(200, json=blocks(DECISIONS))
    )
    data = await notion.customer_docs("Northwind Freight", date(2026, 12, 16))
    request = search.calls.last.request
    assert request.headers["Notion-Version"] == "2022-06-28"
    assert request.headers["Authorization"] == "Bearer secret_test"
    assert {d["kind"] for d in data["docs"]} == {"decision_log", "runbook", "meeting_notes"}
    assert all(d["title"].startswith("Northwind Freight") for d in data["docs"])
    assert len(data["open_decisions"]) == 2
    assert [d["due"] for d in data["overdue_decisions"]] == ["2026-12-05"]


@respx.mock
async def test_page_text_keeps_todo_state(notion):
    respx.get(f"https://api.notion.com/v1/blocks/{DECISIONS}/children").mock(
        return_value=httpx.Response(200, json=blocks(DECISIONS))
    )
    text = await notion.page_text(DECISIONS)
    assert "[ ] Who owns WMS token rotation" in text
    assert "[x] Order sync goes through a queue" in text


@respx.mock
async def test_429_uses_retry_after(notion, clock):
    respx.post("https://api.notion.com/v1/search").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "30"}, json={"code": "rate_limited"})
    )
    result = await notion.guard.call("k", lambda: notion.search_pages("x"))
    assert result.status is Status.RATE_LIMITED
    assert result.retry_at == clock.t + 30


@respx.mock
async def test_page_not_shared_with_integration_is_not_found(notion):
    respx.get(f"https://api.notion.com/v1/blocks/{DECISIONS}/children").mock(
        return_value=httpx.Response(404, json={"code": "object_not_found"})
    )
    result = await notion.guard.call("k", lambda: notion.page_text(DECISIONS))
    assert result.status is Status.NOT_FOUND


@respx.mock
async def test_results_not_a_list_is_malformed(notion):
    respx.post("https://api.notion.com/v1/search").mock(return_value=httpx.Response(200, json={"results": None}))
    result = await notion.guard.call("k", lambda: notion.search_pages("x"))
    assert result.status is Status.MALFORMED


@respx.mock
async def test_page_without_properties_is_malformed(notion):
    respx.post("https://api.notion.com/v1/search").mock(
        return_value=httpx.Response(200, json={"results": [{"id": "abc", "object": "page"}]})
    )
    result = await notion.guard.call("k", lambda: notion.search_pages("x"))
    assert result.status is Status.MALFORMED


def test_doc_kind():
    assert doc_kind("Acme - Decision log") == "decision_log"
    assert doc_kind("Acme - Runbook") == "runbook"
    assert doc_kind("Acme - Meeting notes 2026-01-01") == "meeting_notes"
    assert doc_kind("Acme - Pricing") == "other"
