"""The five jobs, independent of MCP.

Every public method takes a Principal and returns a plain dict. Fan-out
methods call each permitted source through its own SourceGuard concurrently
and always return a `sources` block, e.g.

    {"github": "rate_limited", "notion": "ok", "postgres": "ok"}

A source that fails never fails the call. See
docs/adr-001-partial-results-when-a-source-fails.md for why.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from engagement_mcp.access import AccessDenied, Principal
from engagement_mcp.config import SOURCES, Customer, Settings, load_customers
from engagement_mcp.resilience import (
    GuardPolicy,
    NotConfigured,
    SourceGuard,
    SourceResult,
    Status,
    utc_iso,
)
from engagement_mcp.sanitize import CONTENT_POLICY
from engagement_mcp.sources.github import GitHubSource
from engagement_mcp.sources.notion import NotionSource
from engagement_mcp.sources.syncdb import (
    PostgresSyncRepository,
    SqliteSyncRepository,
    SyncRepository,
    summarize,
)

DEFAULT_POLICIES = {
    "github": GuardPolicy(timeout_s=6.0, deadline_s=10.0, retries=2),
    "notion": GuardPolicy(timeout_s=8.0, deadline_s=12.0, retries=2),
    "postgres": GuardPolicy(timeout_s=4.0, deadline_s=8.0, retries=1),
}

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "unknown": 3}


class BadRequest(Exception):
    pass


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_since(value: str | None, now: datetime) -> datetime:
    if not value:
        return now - timedelta(days=7)
    text = value.strip()
    if text.endswith("d") and text[:-1].isdigit():
        return now - timedelta(days=int(text[:-1]))
    if text.endswith("h") and text[:-1].isdigit():
        return now - timedelta(hours=int(text[:-1]))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BadRequest(f"since must be an ISO date/time or a span like 7d or 12h, got {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if parsed > now:
        raise BadRequest("since is in the future")
    return parsed


@dataclass
class EngagementService:
    settings: Settings
    customers: dict[str, Customer]
    github: GitHubSource | None
    notion: NotionSource | None
    syncdb: SyncRepository | None
    guards: dict[str, SourceGuard]
    clock: Callable[[], float] = time.time
    backends: dict[str, str] = field(default_factory=dict)

    # -- construction -----------------------------------------------------
    @classmethod
    def build(
        cls,
        settings: Settings,
        *,
        policies: dict[str, GuardPolicy] | None = None,
        github_transport: Any = None,
        notion_transport: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> EngagementService:
        from engagement_mcp import demo

        policies = {**DEFAULT_POLICIES, **(policies or {})}
        guards = {name: SourceGuard(name, policies[name], clock=clock) for name in SOURCES}
        backends = {name: settings.backend(name) for name in SOURCES}

        if github_transport is None and backends["github"] == "demo":
            github_transport = demo.GitHubFixtureTransport(settings.demo_faults.get("github"))
        github = GitHubSource.build(settings.github_token, guards["github"], transport=github_transport)
        github.clock = clock

        notion = None
        if backends["notion"] != "not_configured" or notion_transport is not None:
            if notion_transport is None and backends["notion"] == "demo":
                notion_transport = demo.NotionFixtureTransport(settings.demo_faults.get("notion"))
            notion = NotionSource.build(settings.notion_token, guards["notion"], transport=notion_transport)
            notion.clock = clock

        syncdb: Any = None
        if settings.database_url:
            syncdb = PostgresSyncRepository(settings.database_url)
        elif settings.sqlite_path:
            syncdb = SqliteSyncRepository(settings.sqlite_path)
        if syncdb is not None and settings.demo and settings.demo_faults.get("postgres"):
            syncdb = demo.DemoSyncRepository(syncdb, settings.demo_faults["postgres"])

        return cls(
            settings=settings,
            customers=load_customers(settings.customers_config),
            github=github,
            notion=notion,
            syncdb=syncdb,
            guards=guards,
            clock=clock,
            backends=backends,
        )

    async def aclose(self) -> None:
        for src in (self.github, self.notion):
            if src is not None:
                await src.aclose()

    # -- helpers ----------------------------------------------------------
    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), UTC)

    def customer_for(self, principal: Principal, slug: str) -> Customer:
        customer = self.customers.get(slug)
        if customer is None or not principal.can_access_customer(slug):
            # Same message for "does not exist" and "not yours": do not leak the customer list.
            raise AccessDenied(f"no customer {slug!r} available to {principal.name}")
        return customer

    def visible_customers(self, principal: Principal) -> list[Customer]:
        return [c for slug, c in self.customers.items() if principal.can_access_customer(slug)]

    async def _run(
        self,
        principal: Principal,
        source: str,
        key: str,
        fn: Callable[[], Awaitable[Any]] | None,
        missing_detail: str | None = None,
    ) -> SourceResult:
        if not principal.can_use_source(source):
            return SourceResult(source, Status.NOT_PERMITTED, detail=f"role {principal.role} cannot read {source}")
        if fn is None:
            return SourceResult(source, Status.NOT_CONFIGURED, detail=missing_detail or f"{source} is not configured")
        return await self.guards[source].call(key, fn)

    def _envelope(self, customer: Customer | None, results: dict[str, SourceResult], **extra: Any) -> dict[str, Any]:
        notes = []
        for name, r in results.items():
            if r.status is Status.OK or r.status is Status.NOT_PERMITTED:
                continue
            if r.stale_as_of is not None:
                notes.append(
                    f"{name} is {r.status.value}; showing cached {name} data from {utc_iso(r.stale_as_of)}. "
                    "Say that it may be out of date."
                )
            else:
                notes.append(
                    f"{name} is {r.status.value}; no {name} data in this answer. Do not infer that there is nothing to report."
                )
        permitted = [n for n, r in results.items() if r.status is not Status.NOT_PERMITTED]
        out: dict[str, Any] = {}
        if customer is not None:
            out["customer"] = customer.slug
            out["display_name"] = customer.display_name
        out["generated_at"] = _iso(self.now())
        out["sources"] = {n: r.status.value for n, r in results.items()}
        out["complete"] = all(results[n].status is Status.OK for n in permitted) and bool(permitted)
        out.update(extra)
        for name, r in results.items():
            out[name] = r.to_dict()
        out["notes"] = notes
        out["content_policy"] = CONTENT_POLICY
        return out

    # -- per-source fetchers ---------------------------------------------
    def _github_snapshot(self, principal: Principal, c: Customer) -> Awaitable[SourceResult]:
        fn = (lambda: self.github.snapshot(c.github_repo)) if (self.github and c.github_repo) else None
        return self._run(principal, "github", f"snapshot:{c.github_repo}", fn, "no github_repo for this customer")

    def _notion_docs(self, principal: Principal, c: Customer) -> Awaitable[SourceResult]:
        today = self.now().date()
        fn = (
            (lambda: self.notion.customer_docs(c.notion_title_prefix, today))
            if (self.notion and c.notion_title_prefix)
            else None
        )
        detail = "NOTION_TOKEN is not set" if self.notion is None else "no notion_title_prefix for this customer"
        return self._run(principal, "notion", f"docs:{c.slug}", fn, detail)

    def _sync_summary(self, principal: Principal, c: Customer, days: int) -> Awaitable[SourceResult]:
        now = self.now()
        db = self.syncdb

        async def fetch() -> dict[str, Any]:
            assert db is not None and c.sync_customer_id
            runs, last = await asyncio.gather(
                db.runs_since(c.sync_customer_id, now - timedelta(days=days)), db.last_success(c.sync_customer_id)
            )
            summary = summarize(runs, last, now, c.stale_sync_hours, days)
            summary["backend"] = db.backend
            return summary

        fn = fetch if (db is not None and c.sync_customer_id) else None
        detail = "neither DATABASE_URL nor ENGAGEMENT_SQLITE_PATH is set" if db is None else "no sync_customer_id"
        return self._run(principal, "postgres", f"sync:{c.slug}:{days}", fn, detail)

    # -- jobs -------------------------------------------------------------
    async def engagement_status(self, principal: Principal, customer: str) -> dict[str, Any]:
        c = self.customer_for(principal, customer)
        gh, nt, pg = await asyncio.gather(
            self._github_snapshot(principal, c), self._notion_docs(principal, c), self._sync_summary(principal, c, 7)
        )
        return self._envelope(c, {"github": gh, "notion": nt, "postgres": pg})

    async def open_risks(self, principal: Principal, customer: str) -> dict[str, Any]:
        c = self.customer_for(principal, customer)
        gh, nt, pg = await asyncio.gather(
            self._github_snapshot(principal, c), self._notion_docs(principal, c), self._sync_summary(principal, c, 7)
        )
        risks: list[dict[str, Any]] = []
        results = {"github": gh, "notion": nt, "postgres": pg}

        for name, r in results.items():
            if r.status is Status.NOT_PERMITTED:
                continue
            if r.data is None:
                risks.append(
                    {
                        "source": name,
                        "severity": "unknown",
                        "risk": f"Could not check {name} ({r.status.value}). Risks from this source are unknown, not absent.",
                    }
                )

        stale = {n: r.stale_as_of is not None for n, r in results.items()}

        if gh.data:
            ci = gh.data.get("latest_ci")
            if ci and ci.get("conclusion") in ("failure", "timed_out", "startup_failure"):
                risks.append(
                    {
                        "source": "github",
                        "severity": "high",
                        "risk": f"Latest CI run on {ci.get('branch')} concluded {ci['conclusion']}",
                        "evidence": ci.get("url"),
                        "from_stale_data": stale["github"],
                    }
                )
            for issue in gh.data.get("open_issues", []):
                labels = {label.lower() for label in issue.get("labels", [])}
                if labels & {"blocker", "p0", "sev1", "severity:high"}:
                    risks.append(
                        {
                            "source": "github",
                            "severity": "high",
                            "risk": f"Open blocker issue #{issue['number']}",
                            "title": issue["title"],
                            "evidence": issue["url"],
                            "from_stale_data": stale["github"],
                        }
                    )
        if nt.data:
            for d in nt.data.get("overdue_decisions", []):
                risks.append(
                    {
                        "source": "notion",
                        "severity": "medium",
                        "risk": f"Decision overdue since {d['due']}",
                        "title": d["decision"],
                        "evidence": d.get("page"),
                        "from_stale_data": stale["notion"],
                    }
                )
        if pg.data:
            for integ in pg.data.get("integrations", []):
                if integ["stale"]:
                    since = integ["hours_since_last_success"]
                    what = "never succeeded" if since is None else f"last succeeded {since}h ago"
                    risks.append(
                        {
                            "source": "postgres",
                            "severity": "high",
                            "risk": f"Sync {integ['integration']} is stale: {what} (threshold {pg.data['stale_after_hours']}h)",
                            "from_stale_data": stale["postgres"],
                        }
                    )
                rate = integ.get("success_rate")
                if rate is not None and rate < 0.8 and integ["runs"] >= 5:
                    risks.append(
                        {
                            "source": "postgres",
                            "severity": "medium",
                            "risk": f"Sync {integ['integration']} succeeded on {round(rate * 100)}% of runs in {pg.data['window_days']} days",
                            "from_stale_data": stale["postgres"],
                        }
                    )

        risks.sort(key=lambda r: SEVERITY_ORDER[r["severity"]])
        summary = {n: r.to_dict() | {"data": None} for n, r in results.items()}
        out = self._envelope(c, results, risks=risks)
        # The risk list is the answer; drop the bulky per-source payloads but keep their status fields.
        for name in SOURCES:
            out[name] = summary[name]
        return out

    async def sync_health(self, principal: Principal, customer: str, days: int = 7) -> dict[str, Any]:
        if not 1 <= days <= 90:
            raise BadRequest("days must be between 1 and 90")
        c = self.customer_for(principal, customer)
        pg = await self._sync_summary(principal, c, days)
        return self._envelope(c, {"postgres": pg})

    async def recent_changes(self, principal: Principal, customer: str, since: str | None = None) -> dict[str, Any]:
        c = self.customer_for(principal, customer)
        now = self.now()
        since_dt = parse_since(since, now)
        since_key = _iso(since_dt)

        gh_fn = (
            (lambda: self.github.changes_since(c.github_repo, since_dt)) if (self.github and c.github_repo) else None
        )

        async def notion_changes() -> dict[str, Any]:
            assert self.notion and c.notion_title_prefix
            pages = await self.notion.search_pages(c.notion_title_prefix)
            mine = [p for p in pages if p["title"].lower().startswith(c.notion_title_prefix.lower())]
            return {"docs_edited": [p for p in mine if (p.get("last_edited") or "") >= since_key]}

        async def sync_changes() -> dict[str, Any]:
            assert self.syncdb and c.sync_customer_id
            runs = await self.syncdb.runs_since(c.sync_customer_id, since_dt)
            failed = [r for r in runs if r.status == "failed"]
            return {
                "runs": len(runs),
                "failed_runs": len(failed),
                "records_written": sum(r.records_written for r in runs),
                "first_failure": _iso(min(r.started_at for r in failed)) if failed else None,
            }

        nt_fn = notion_changes if (self.notion and c.notion_title_prefix) else None
        pg_fn = sync_changes if (self.syncdb and c.sync_customer_id) else None
        gh, nt, pg = await asyncio.gather(
            self._run(principal, "github", f"changes:{c.github_repo}:{since_key}", gh_fn),
            self._run(principal, "notion", f"changes:{c.slug}:{since_key}", nt_fn),
            self._run(principal, "postgres", f"changes:{c.slug}:{since_key}", pg_fn),
        )
        return self._envelope(c, {"github": gh, "notion": nt, "postgres": pg}, since=since_key)

    async def search_engagement_docs(
        self, principal: Principal, query: str, customer: str | None = None, fetch_text: int = 3
    ) -> dict[str, Any]:
        query = (query or "").strip()
        if not query or len(query) > 200:
            raise BadRequest("query must be 1 to 200 characters")
        scope = [self.customer_for(principal, customer)] if customer else self.visible_customers(principal)
        prefixes = {c.slug: c.notion_title_prefix for c in scope if c.notion_title_prefix}
        notion = self.notion

        async def search() -> dict[str, Any]:
            if not prefixes:
                raise NotConfigured("no customer in scope has a notion_title_prefix")
            assert notion is not None
            hits = []
            for page in await notion.search_pages(query):
                owner = next((s for s, p in prefixes.items() if page["title"].lower().startswith(p.lower())), None)
                if owner is None:
                    continue  # page is shared with the integration but belongs to a customer this user cannot see
                hits.append(page | {"customer": owner})
            texts = await asyncio.gather(*(notion.page_text(h["id"], 1500) for h in hits[:fetch_text]))
            for hit, text in zip(hits, texts, strict=False):
                hit["text"] = text
            return {"query": query, "results": hits}

        key = f"search:{query.lower()}:{','.join(sorted(prefixes))}"
        nt = await self._run(principal, "notion", key, search if notion else None, "NOTION_TOKEN is not set")
        return self._envelope(None, {"notion": nt}, scope=sorted(prefixes))

    def health(self) -> dict[str, Any]:
        return {
            name: {
                "backend": self.backends.get(name),
                "breaker": self.guards[name].breaker.state,
                "rate_limited_until": utc_iso(self.guards[name].blocked_until)
                if self.guards[name].blocked_until
                else None,
            }
            for name in SOURCES
        }
