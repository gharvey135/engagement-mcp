"""Demo backends: fixture responses served through the real client code.

In demo mode the GitHub and Notion sources still build real httpx clients and
still run every parser and every error path. Only the transport is swapped
for an httpx.MockTransport that answers from JSON files shaped like the real
API responses. The fixture content is synthetic.

ENGAGEMENT_DEMO_FAULTS lets you watch the failure handling without breaking a
real service, e.g. ENGAGEMENT_DEMO_FAULTS="github:rate_limited,notion:slow".
Modes: down, slow, rate_limited, malformed, server_error, auth_failed.

Notion's search endpoint is full-text; the fixture router imitates that with
a non-API `_demo_text` field on each fixture page.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any

import httpx

from engagement_mcp.resilience import Unavailable
from engagement_mcp.sources.syncdb import SyncRun

FAULT_MODES = ("down", "slow", "rate_limited", "malformed", "server_error", "auth_failed")


def fixture_root() -> Path:
    return Path(str(resources.files("engagement_mcp") / "fixtures"))


def _load(path: Path) -> Any:
    return json.loads(path.read_text())


def fault_response(mode: str | None, request: httpx.Request, source: str = "github") -> httpx.Response | None:
    """Return a canned failure for `mode`, or None to serve normally. 'slow' is handled by the caller."""
    if mode is None or mode == "slow":
        return None
    if mode == "down":
        raise httpx.ConnectError("demo fault: connection refused", request=request)
    if mode == "rate_limited":
        if source == "notion":  # Notion signals rate limits with 429 and Retry-After
            return httpx.Response(429, headers={"Retry-After": "30"}, json={"code": "rate_limited"}, request=request)
        reset = int(time.time()) + 900
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset), "Retry-After": "900"},
            json={"message": "API rate limit exceeded"},
            request=request,
        )
    if mode == "malformed":
        return httpx.Response(
            200, content=b"<html>Service temporarily replaced by a captive portal</html>", request=request
        )
    if mode == "server_error":
        return httpx.Response(503, json={"message": "unavailable"}, request=request)
    if mode == "auth_failed":
        return httpx.Response(401, json={"message": "Bad credentials"}, request=request)
    raise ValueError(f"unknown demo fault mode: {mode}")


class _FixtureTransport(httpx.AsyncBaseTransport):
    source = "github"

    def __init__(self, fault: str | None, slow_s: float = 30.0):
        self.fault = fault
        self.slow_s = slow_s
        self.root = fixture_root()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.fault == "slow":
            await asyncio.sleep(self.slow_s)
        failure = fault_response(self.fault, request, self.source)
        if failure is not None:
            return failure
        body = self.route(request)
        if body is None:
            return httpx.Response(404, json={"message": "Not Found"}, request=request)
        return httpx.Response(
            200,
            json=body,
            headers={"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": str(int(time.time()) + 3600)},
            request=request,
        )

    def route(self, request: httpx.Request) -> Any:  # pragma: no cover - overridden
        raise NotImplementedError


class GitHubFixtureTransport(_FixtureTransport):
    FILES = {
        "issues": "issues.json",
        "pulls": "pulls.json",
        "actions": "actions_runs.json",
        "releases": "releases.json",
    }

    def route(self, request: httpx.Request) -> Any:
        parts = request.url.path.strip("/").split("/")
        # /repos/{owner}/{repo}/{resource}[/...]
        if len(parts) < 4 or parts[0] != "repos":
            return None
        repo_dir = self.root / "github" / f"{parts[1]}__{parts[2]}"
        name = self.FILES.get(parts[3])
        if not name or not (repo_dir / name).exists():
            return None
        return _load(repo_dir / name)


class NotionFixtureTransport(_FixtureTransport):
    source = "notion"

    def route(self, request: httpx.Request) -> Any:
        path = request.url.path
        if path == "/v1/search":
            query = (json.loads(request.content or b"{}").get("query") or "").lower()
            pages = _load(self.root / "notion" / "search.json")["results"]

            def title(page: dict[str, Any]) -> str:
                for prop in page["properties"].values():
                    if prop.get("type") == "title":
                        return "".join(t["plain_text"] for t in prop["title"])
                return ""

            words = query.split()
            hits = [p for p in pages if all(w in (title(p) + " " + p.get("_demo_text", "")).lower() for w in words)]
            return {"object": "list", "results": hits, "has_more": False, "next_cursor": None}
        if path.startswith("/v1/blocks/") and path.endswith("/children"):
            page_id = path.split("/")[3]
            file = self.root / "notion" / "blocks" / f"{page_id}.json"
            return _load(file) if file.exists() else None
        return None


class DemoSyncRepository:
    """Wraps a real repository and injects a fault for the postgres source."""

    def __init__(self, inner: Any, fault: str | None):
        self.inner = inner
        self.fault = fault
        self.backend = f"{inner.backend}+fault:{fault}" if fault else inner.backend

    async def _maybe_fail(self) -> None:
        if self.fault == "slow":
            await asyncio.sleep(30)
        elif self.fault in ("down", "server_error"):
            raise Unavailable("demo fault: could not connect to the sync database")
        elif self.fault == "auth_failed":
            from engagement_mcp.resilience import AuthFailed

            raise AuthFailed("demo fault: password authentication failed")

    async def runs_since(self, customer_id: str, since: datetime) -> list[SyncRun]:
        await self._maybe_fail()
        if self.fault == "malformed":
            from engagement_mcp.resilience import Malformed

            raise Malformed("demo fault: sync_runs has an unknown status: 'SUCCES'")
        return await self.inner.runs_since(customer_id, since)

    async def last_success(self, customer_id: str) -> dict[str, dict[str, datetime | None]]:
        await self._maybe_fail()
        return await self.inner.last_success(customer_id)
