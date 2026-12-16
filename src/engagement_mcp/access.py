"""Role-based access control and the audit log.

A principal is a user with one role and a set of customers. The role decides
which sources the user can reach; the customer list decides which accounts.
Tools are mapped to the sources they read, so a tool whose sources the role
cannot reach is hidden from tools/list and refused at call time.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import yaml

from engagement_mcp.config import SOURCES

# Which sources each tool reads. A tool is visible if the role can reach at least one.
TOOL_SOURCES: dict[str, frozenset[str]] = {
    "engagement_status": frozenset(SOURCES),
    "open_risks": frozenset(SOURCES),
    "recent_changes": frozenset(SOURCES),
    "search_engagement_docs": frozenset({"notion"}),
    "sync_health": frozenset({"postgres"}),
}

ALL = "*"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AccessDenied(Exception):
    pass


@dataclass(frozen=True)
class Principal:
    name: str
    role: str
    sources: frozenset[str]
    customers: frozenset[str]  # contains "*" for every customer

    def can_use_source(self, source: str) -> bool:
        return source in self.sources

    def can_see_tool(self, tool: str) -> bool:
        needed = TOOL_SOURCES.get(tool)
        return bool(needed and needed & self.sources)

    def can_access_customer(self, slug: str) -> bool:
        return ALL in self.customers or slug in self.customers


ANONYMOUS = Principal(name="anonymous", role="none", sources=frozenset(), customers=frozenset())


class AccessPolicy:
    def __init__(self, roles: dict[str, frozenset[str]], users: list[dict[str, Any]]):
        self.roles = roles
        self.users = users

    @classmethod
    def from_yaml(cls, path: Path) -> AccessPolicy:
        raw = yaml.safe_load(Path(path).read_text()) or {}
        roles = {}
        for name, body in (raw.get("roles") or {}).items():
            sources = frozenset((body or {}).get("sources") or [])
            unknown = sources - set(SOURCES)
            if unknown:
                raise ValueError(f"role {name} names unknown sources: {sorted(unknown)}")
            roles[name] = sources
        users = list(raw.get("users") or [])
        for user in users:
            if user.get("role") not in roles:
                raise ValueError(f"user {user.get('name')} has unknown role {user.get('role')}")
        return cls(roles, users)

    def _principal(self, user: dict[str, Any]) -> Principal:
        customers = user.get("customers") or []
        if customers == ALL:
            customers = [ALL]
        return Principal(
            name=user["name"],
            role=user["role"],
            sources=self.roles[user["role"]],
            customers=frozenset(customers),
        )

    def for_user(self, name: str | None) -> Principal:
        for user in self.users:
            if name and user.get("name") == name:
                return self._principal(user)
        return ANONYMOUS

    def for_token(self, token: str | None) -> Principal:
        if not token:
            return ANONYMOUS
        digest = hash_token(token)
        for user in self.users:
            expected = user.get("token_sha256")
            if expected and hmac.compare_digest(expected, digest):
                return self._principal(user)
        return ANONYMOUS


class AuditLog:
    """One JSON line per tool call. Never contains credentials or tool output."""

    def __init__(self, path: str | None = None, stream: TextIO | None = None):
        self.path = path
        self.stream = stream

    def write(self, **fields: Any) -> dict[str, Any]:
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **fields}
        line = json.dumps(record, sort_keys=True)
        if self.path:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        else:
            print(line, file=self.stream or sys.stderr, flush=True)
        return record
