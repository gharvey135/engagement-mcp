"""Settings from the environment, customers from YAML.

Credentials are read from environment variables only. Nothing in this module
writes a credential anywhere.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

import yaml

SOURCES = ("github", "notion", "postgres")


@dataclass(frozen=True)
class Customer:
    slug: str
    display_name: str
    github_repo: str | None
    notion_title_prefix: str | None
    sync_customer_id: str | None
    stale_sync_hours: float = 6.0


def _default_path(name: str) -> Path:
    return Path(str(resources.files("engagement_mcp") / "defaults" / name))


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def parse_faults(value: str | None) -> dict[str, str]:
    """ENGAGEMENT_DEMO_FAULTS="github:rate_limited,notion:timeout" -> {"github": "rate_limited", ...}."""
    faults: dict[str, str] = {}
    for part in (value or "").split(","):
        if ":" in part:
            source, mode = part.split(":", 1)
            faults[source.strip()] = mode.strip()
    return faults


@dataclass
class Settings:
    github_token: str | None = None
    notion_token: str | None = None
    database_url: str | None = None
    sqlite_path: str | None = None
    demo: bool = False
    demo_faults: dict[str, str] = field(default_factory=dict)
    access_config: Path = field(default_factory=lambda: _default_path("access.yaml"))
    customers_config: Path = field(default_factory=lambda: _default_path("customers.yaml"))
    audit_log: str | None = None
    user: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        s = cls(
            github_token=env.get("GITHUB_TOKEN") or None,
            notion_token=env.get("NOTION_TOKEN") or None,
            database_url=env.get("DATABASE_URL") or None,
            sqlite_path=env.get("ENGAGEMENT_SQLITE_PATH") or None,
            demo=_truthy(env.get("ENGAGEMENT_DEMO")),
            demo_faults=parse_faults(env.get("ENGAGEMENT_DEMO_FAULTS")),
            audit_log=env.get("ENGAGEMENT_AUDIT_LOG") or None,
            user=env.get("ENGAGEMENT_USER") or None,
        )
        if env.get("ENGAGEMENT_ACCESS_CONFIG"):
            s.access_config = Path(env["ENGAGEMENT_ACCESS_CONFIG"])
        if env.get("ENGAGEMENT_CUSTOMERS_CONFIG"):
            s.customers_config = Path(env["ENGAGEMENT_CUSTOMERS_CONFIG"])
        return s

    def backend(self, source: str) -> str:
        """Which backend a source will use: live, demo fixtures, or not configured."""
        if source == "github":
            return "live" if self.github_token else ("demo" if self.demo else "live_unauthenticated")
        if source == "notion":
            return "live" if self.notion_token else ("demo" if self.demo else "not_configured")
        if source == "postgres":
            if self.database_url:
                return "postgres"
            return "sqlite" if self.sqlite_path else "not_configured"
        raise ValueError(source)


def load_customers(path: Path) -> dict[str, Customer]:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    customers = {}
    for slug, body in (raw.get("customers") or {}).items():
        body = body or {}
        customers[slug] = Customer(
            slug=slug,
            display_name=body.get("display_name", slug),
            github_repo=body.get("github_repo"),
            notion_title_prefix=body.get("notion_title_prefix"),
            sync_customer_id=body.get("sync_customer_id"),
            stale_sync_hours=float(body.get("stale_sync_hours", 6)),
        )
    return customers
