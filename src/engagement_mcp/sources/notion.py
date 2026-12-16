"""Notion source: engagement docs (decision log, runbook, meeting notes).

Uses the public Notion API with an internal integration token. The
integration only sees pages that have been explicitly shared with it, which
is the first layer of scoping. The second layer is a title prefix per
customer (for example "Northwind Freight - Decision log"), configured in
customers.yaml.

Overdue decisions convention: in a page whose title contains "Decision log",
each open decision is an unchecked to-do block whose text contains
"due YYYY-MM-DD". Checked to-dos are decided.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx

from engagement_mcp.resilience import Malformed, SourceGuard
from engagement_mcp.sanitize import clean_text
from engagement_mcp.sources.http import json_body, raise_for_status, send

API = "https://api.notion.com"
NOTION_VERSION = "2022-06-28"
_DUE = re.compile(r"\bdue (\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
_TEXT_BLOCKS = (
    "paragraph",
    "heading_1",
    "heading_2",
    "heading_3",
    "bulleted_list_item",
    "numbered_list_item",
    "to_do",
    "quote",
    "callout",
    "toggle",
)


def page_title(page: dict[str, Any]) -> str:
    props = page.get("properties")
    if not isinstance(props, dict):
        raise Malformed("Notion page has no properties object")
    for prop in props.values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            parts = prop.get("title") or []
            return "".join(p.get("plain_text", "") for p in parts if isinstance(p, dict))
    return ""


def _rich_text(block: dict[str, Any]) -> str:
    body = block.get(block.get("type", ""), {})
    if not isinstance(body, dict):
        return ""
    return "".join(p.get("plain_text", "") for p in body.get("rich_text", []) if isinstance(p, dict))


def doc_kind(title: str) -> str:
    lowered = title.lower()
    if "decision" in lowered:
        return "decision_log"
    if "runbook" in lowered:
        return "runbook"
    if "meeting" in lowered or "notes" in lowered:
        return "meeting_notes"
    return "other"


class NotionSource:
    name = "notion"

    def __init__(self, client: httpx.AsyncClient, guard: SourceGuard, clock: Callable[[], float] = time.time):
        self.client = client
        self.guard = guard
        self.clock = clock

    @classmethod
    def build(cls, token: str | None, guard: SourceGuard, transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Notion-Version": NOTION_VERSION, "User-Agent": "engagement-mcp"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        client = httpx.AsyncClient(base_url=API, headers=headers, transport=transport, timeout=10.0)
        return cls(client, guard)

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await send(self.client, method, path, **kwargs)
        raise_for_status(response, source="Notion", now=self.clock())
        return json_body(response, source="Notion")

    async def search_pages(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        body = await self._request(
            "POST",
            "/v1/search",
            json={
                "query": query,
                "filter": {"property": "object", "value": "page"},
                "sort": {"direction": "descending", "timestamp": "last_edited_time"},
                "page_size": limit,
            },
        )
        if not isinstance(body, dict) or not isinstance(body.get("results"), list):
            raise Malformed("Notion search response had no results list")
        pages = []
        for raw in body["results"]:
            if not isinstance(raw, dict) or "id" not in raw:
                raise Malformed("Notion search result missing id")
            title = page_title(raw)
            pages.append(
                {
                    "id": raw["id"],
                    "title": clean_text(title, 200),
                    "kind": doc_kind(title),
                    "last_edited": raw.get("last_edited_time"),
                    "url": raw.get("url"),
                }
            )
        return pages

    async def page_blocks(self, page_id: str) -> list[dict[str, Any]]:
        body = await self._request("GET", f"/v1/blocks/{page_id}/children", params={"page_size": 100})
        if not isinstance(body, dict) or not isinstance(body.get("results"), list):
            raise Malformed("Notion block children response had no results list")
        blocks = []
        for raw in body["results"]:
            if not isinstance(raw, dict) or "type" not in raw:
                raise Malformed("Notion block missing type")
            if raw["type"] not in _TEXT_BLOCKS:
                continue
            entry: dict[str, Any] = {"type": raw["type"], "text": _rich_text(raw)}
            if raw["type"] == "to_do":
                entry["checked"] = bool(raw.get("to_do", {}).get("checked"))
            blocks.append(entry)
        return blocks

    async def page_text(self, page_id: str, limit: int = 2000) -> str:
        blocks = await self.page_blocks(page_id)
        lines = []
        for b in blocks:
            prefix = ""
            if b["type"] == "to_do":
                prefix = "[x] " if b.get("checked") else "[ ] "
            elif b["type"].startswith("heading"):
                prefix = "# "
            lines.append(prefix + b["text"])
        return clean_text(" | ".join(line for line in lines if line.strip()), limit)

    async def open_decisions(self, page_id: str) -> list[dict[str, Any]]:
        out = []
        for b in await self.page_blocks(page_id):
            if b["type"] != "to_do" or b.get("checked"):
                continue
            match = _DUE.search(b["text"])
            out.append({"decision": clean_text(b["text"], 240), "due": match.group(1) if match else None})
        return out

    async def customer_docs(self, prefix: str, today: date) -> dict[str, Any]:
        pages = [p for p in await self.search_pages(prefix) if p["title"].lower().startswith(prefix.lower())]
        decision_pages = [p for p in pages if p["kind"] == "decision_log"]
        decisions: list[dict[str, Any]] = []
        if decision_pages:
            results = await asyncio.gather(*(self.open_decisions(p["id"]) for p in decision_pages[:2]))
            for page, items in zip(decision_pages, results, strict=False):
                for item in items:
                    item["page"] = page["title"]
                    item["overdue"] = bool(item["due"] and item["due"] < today.isoformat())
                    decisions.append(item)
        return {
            "docs": pages[:10],
            "open_decisions": decisions,
            "overdue_decisions": [d for d in decisions if d["overdue"]],
        }

    async def aclose(self) -> None:
        await self.client.aclose()
