"""Launch the real console entry point over stdio, the way Claude Desktop / Claude Code would."""

import os
import sys

from mcp import Client, StdioServerParameters


async def test_stdio_server_lists_role_filtered_tools_and_answers(demo_db, tmp_path):
    audit = tmp_path / "audit.jsonl"
    env = {
        **os.environ,
        "ENGAGEMENT_DEMO": "1",
        "ENGAGEMENT_SQLITE_PATH": str(demo_db),
        "ENGAGEMENT_USER": "priya",
        "ENGAGEMENT_AUDIT_LOG": str(audit),
    }
    env.pop("GITHUB_TOKEN", None)
    env.pop("NOTION_TOKEN", None)
    env.pop("DATABASE_URL", None)
    params = StdioServerParameters(command=sys.executable, args=["-m", "engagement_mcp.cli", "serve"], env=env)
    async with Client(params) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        result = await client.call_tool("engagement_status", {"customer": "northwind-freight"})
    assert "search_engagement_docs" not in tools
    assert not result.is_error
    lines = audit.read_text().strip().splitlines()
    assert '"user": "priya"' in lines[-1] and '"decision": "allowed"' in lines[-1]
