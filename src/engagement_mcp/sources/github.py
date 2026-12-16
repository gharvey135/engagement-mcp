"""GitHub REST source: the customer's integration repository.

Reads open issues, open pull requests, the latest Actions run and recent
releases. Read-only. Rate-limit aware: when GitHub says the budget is spent,
the source tells its guard to stop calling until the reset time instead of
burning retries against a wall.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from engagement_mcp.resilience import Malformed, RateLimited, SourceGuard
from engagement_mcp.sanitize import clean_text
from engagement_mcp.sources.http import json_body, raise_for_status, retry_after_seconds, send

API = "https://api.github.com"


def _rate_limit_reset(response: httpx.Response, now: float) -> float | None:
    """Return the epoch time the caller may try again, if this response says we are limited."""
    remaining = response.headers.get("X-RateLimit-Remaining")
    retry_after = retry_after_seconds(response)
    if retry_after is not None and response.status_code in (403, 429):
        return now + retry_after
    if remaining == "0":
        reset = response.headers.get("X-RateLimit-Reset")
        try:
            return float(reset) if reset else now + 60.0
        except ValueError:
            return now + 60.0
    return None


def _require(item: Any, keys: tuple[str, ...], what: str) -> dict[str, Any]:
    if not isinstance(item, dict) or any(k not in item for k in keys):
        raise Malformed(f"GitHub {what} entry missing one of {', '.join(keys)}")
    return item


def _require_list(body: Any, what: str) -> list[Any]:
    if not isinstance(body, list):
        raise Malformed(f"GitHub {what} response was not a list")
    return body


class GitHubSource:
    name = "github"

    def __init__(
        self,
        client: httpx.AsyncClient,
        guard: SourceGuard,
        clock: Callable[[], float] = time.time,
    ):
        self.client = client
        self.guard = guard
        self.clock = clock

    @classmethod
    def build(cls, token: str | None, guard: SourceGuard, transport: httpx.AsyncBaseTransport | None = None):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "engagement-mcp",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        client = httpx.AsyncClient(base_url=API, headers=headers, transport=transport, timeout=10.0)
        return cls(client, guard)

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = await send(self.client, "GET", path, params=params)
        now = self.clock()
        reset = _rate_limit_reset(response, now)
        if reset is not None:
            if response.status_code in (403, 429):
                raise RateLimited("GitHub API rate limit reached", retry_at=reset)
            # This call succeeded but spent the last request in the budget. Stop
            # calling until reset so the next tool call answers immediately.
            self.guard.block_until(reset, "GitHub API rate limit budget is spent")
        raise_for_status(response, source="GitHub", now=now)
        return json_body(response, source="GitHub")

    # -- individual reads -------------------------------------------------
    async def open_issues(self, repo: str, since: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"state": "open", "per_page": 30, "sort": "updated"}
        if since:
            params["since"] = since
        body = _require_list(await self._get(f"/repos/{repo}/issues", params), "issues")
        out = []
        for raw in body:
            item = _require(raw, ("number", "title", "html_url"), "issue")
            if "pull_request" in item:  # the issues endpoint also lists PRs
                continue
            out.append(
                {
                    "number": item["number"],
                    "title": clean_text(item["title"], 200),
                    "labels": [
                        clean_text(lb.get("name", ""), 40) for lb in item.get("labels", []) if isinstance(lb, dict)
                    ],
                    "updated_at": item.get("updated_at"),
                    "url": item["html_url"],
                }
            )
        return out

    async def open_pulls(self, repo: str) -> list[dict[str, Any]]:
        params = {"state": "open", "per_page": 30, "sort": "updated", "direction": "desc"}
        body = _require_list(await self._get(f"/repos/{repo}/pulls", params), "pulls")
        out = []
        for raw in body:
            item = _require(raw, ("number", "title", "html_url"), "pull request")
            out.append(
                {
                    "number": item["number"],
                    "title": clean_text(item["title"], 200),
                    "draft": bool(item.get("draft")),
                    "updated_at": item.get("updated_at"),
                    "url": item["html_url"],
                }
            )
        return out

    async def latest_ci_run(self, repo: str) -> dict[str, Any] | None:
        body = await self._get(f"/repos/{repo}/actions/runs", {"per_page": 1})
        if not isinstance(body, dict) or not isinstance(body.get("workflow_runs"), list):
            raise Malformed("GitHub actions/runs response had no workflow_runs list")
        if not body["workflow_runs"]:
            return None
        run = _require(body["workflow_runs"][0], ("status", "html_url"), "workflow run")
        return {
            "workflow": clean_text(run.get("name") or "", 80),
            "branch": run.get("head_branch"),
            "status": run["status"],
            "conclusion": run.get("conclusion"),
            "created_at": run.get("created_at"),
            "url": run["html_url"],
        }

    async def releases(self, repo: str, limit: int = 5) -> list[dict[str, Any]]:
        body = _require_list(await self._get(f"/repos/{repo}/releases", {"per_page": limit}), "releases")
        out = []
        for raw in body:
            item = _require(raw, ("tag_name", "html_url"), "release")
            out.append(
                {
                    "tag": clean_text(item["tag_name"], 60),
                    "name": clean_text(item.get("name") or "", 120),
                    "published_at": item.get("published_at"),
                    "url": item["html_url"],
                }
            )
        return out

    # -- job-shaped reads -------------------------------------------------
    async def snapshot(self, repo: str) -> dict[str, Any]:
        issues, pulls, ci, releases = await asyncio.gather(
            self.open_issues(repo), self.open_pulls(repo), self.latest_ci_run(repo), self.releases(repo)
        )
        return {
            "repo": repo,
            "open_issue_count": len(issues),
            "open_issues": issues[:10],
            "open_pr_count": len(pulls),
            "open_prs": pulls[:10],
            "latest_ci": ci,
            "recent_releases": releases[:3],
        }

    async def changes_since(self, repo: str, since: datetime) -> dict[str, Any]:
        since_iso = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        issues, pulls, releases = await asyncio.gather(
            self.open_issues(repo, since=since_iso), self.open_pulls(repo), self.releases(repo, limit=10)
        )

        def after(ts: str | None) -> bool:
            return bool(ts) and ts >= since_iso

        return {
            "repo": repo,
            "issues_updated": issues,
            "prs_updated": [p for p in pulls if after(p["updated_at"])],
            "releases": [r for r in releases if after(r["published_at"])],
        }

    async def aclose(self) -> None:
        await self.client.aclose()
