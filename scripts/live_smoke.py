"""Live smoke test: real read-only calls, per-source status printed.

    GITHUB_TOKEN=... python scripts/live_smoke.py [owner/repo]

Uses whatever credentials are in the environment (GITHUB_TOKEN, NOTION_TOKEN,
DATABASE_URL or ENGAGEMENT_SQLITE_PATH). Sources without credentials report
not_configured; that is expected. Demo mode is forced off. The token is
never printed.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

from engagement_mcp.access import Principal
from engagement_mcp.config import SOURCES, Customer, Settings
from engagement_mcp.service import EngagementService

DEFAULT_REPO = "gharvey135/integration-patterns"


async def main(repo: str) -> int:
    if not os.environ.get("GITHUB_TOKEN"):
        print("GITHUB_TOKEN is not set; skipping live smoke test.")
        return 0
    settings = Settings.from_env()
    settings.demo = False
    settings.demo_faults = {}
    svc = EngagementService.build(settings)
    svc.customers = {
        "smoke": Customer(
            slug="smoke",
            display_name="Live smoke test",
            github_repo=repo,
            notion_title_prefix=os.environ.get("SMOKE_NOTION_PREFIX"),
            sync_customer_id=os.environ.get("SMOKE_SYNC_CUSTOMER_ID"),
        )
    }
    lead = Principal("smoke", "lead", frozenset(SOURCES), frozenset({"*"}))
    try:
        started = time.monotonic()
        out = await svc.engagement_status(lead, "smoke")
        elapsed = time.monotonic() - started
    finally:
        await svc.aclose()

    print(f"repo: {repo}")
    print(f"elapsed: {elapsed:.2f}s")
    for name in SOURCES:
        section = out[name]
        line = f"{name:9} {section['status']}"
        if section.get("detail"):
            line += f"  ({section['detail']})"
        print(line)
    gh = out["github"]["data"]
    if gh:
        ci = gh["latest_ci"] or {}
        print(
            f"github: {gh['open_issue_count']} open issues, {gh['open_pr_count']} open PRs, "
            f"latest CI {ci.get('status')}/{ci.get('conclusion')} on {ci.get('branch')}, "
            f"{len(gh['recent_releases'])} recent releases"
        )
    print(f"sources block: {out['sources']}")
    return 0 if out["sources"]["github"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_REPO)))
