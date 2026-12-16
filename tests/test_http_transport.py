"""End to end over streamable HTTP: identity comes from the bearer token, never from the environment."""

import asyncio
import socket

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from engagement_mcp.server import EngagementServer

from .conftest import ListAudit


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def http_server(service_factory, policy):
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    audit = ListAudit()
    # stdio_user is set on purpose: the HTTP transport must ignore it.
    server = EngagementServer(
        service_factory(), policy, audit, transport="http", stdio_user="georgia", http_base_url=base
    )
    app = server.streamable_http_app(stateless_http=True, json_response=True)
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    task = asyncio.create_task(uv.serve())
    for _ in range(100):
        if uv.started:
            break
        await asyncio.sleep(0.05)
    yield base, audit
    uv.should_exit = True
    await task


def client_for(base: str, token: str | None) -> Client:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    http = httpx2.AsyncClient(headers=headers, timeout=10)
    return Client(streamable_http_client(f"{base}/mcp", http_client=http))


async def test_missing_token_gets_401(http_server):
    base, _ = http_server
    async with httpx2.AsyncClient() as http:
        response = await http.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401


async def test_wrong_token_gets_401(http_server):
    base, _ = http_server
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer guess"}) as http:
        response = await http.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401


async def test_engineer_token_sees_engineer_tools(http_server):
    base, audit = http_server
    async with client_for(base, "demo-token-priya") as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        result = await client.call_tool("search_engagement_docs", {"query": "token"})
    assert "search_engagement_docs" not in tools and "sync_health" in tools
    assert result.is_error
    assert audit.records[-1]["user"] == "priya"


async def test_lead_token_can_call_fan_out(http_server):
    base, audit = http_server
    async with client_for(base, "demo-token-georgia") as client:
        result = await client.call_tool("engagement_status", {"customer": "lumen-health"})
    assert not result.is_error
    assert audit.records[-1]["user"] == "georgia" and audit.records[-1]["decision"] == "allowed"
