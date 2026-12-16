"""Access control: tool visibility per role, call-time refusal, customer scoping, audit."""

import json

import pytest
from mcp import Client

from engagement_mcp.access import AccessPolicy, hash_token
from engagement_mcp.server import EngagementServer, HashedTokenVerifier

from .conftest import ListAudit

ALL_TOOLS = {"engagement_status", "open_risks", "recent_changes", "search_engagement_docs", "sync_health"}


@pytest.fixture
def make_server(service_factory, policy):
    def factory(user, faults=None):
        audit = ListAudit()
        server = EngagementServer(service_factory(faults=faults), policy, audit, transport="stdio", stdio_user=user)
        return server, audit

    return factory


def payload(result):
    assert not result.is_error, result.content
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


@pytest.mark.parametrize(
    "user,expected",
    [
        ("priya", ALL_TOOLS - {"search_engagement_docs"}),  # engineer: github + postgres
        ("marcus", ALL_TOOLS),  # account_manager: notion + postgres
        ("georgia", ALL_TOOLS),  # lead: everything
        ("mallory", set()),  # not in access.yaml
        (None, set()),  # ENGAGEMENT_USER unset
    ],
)
async def test_tool_list_is_filtered_by_role(make_server, user, expected):
    server, _ = make_server(user)
    async with Client(server) as client:
        tools = await client.list_tools()
    assert {t.name for t in tools.tools} == expected


async def test_hidden_tool_is_refused_at_call_time_and_audited(make_server):
    server, audit = make_server("priya")
    async with Client(server) as client:
        result = await client.call_tool("search_engagement_docs", {"query": "token"})
    assert result.is_error
    assert "not available to role 'engineer'" in result.content[0].text
    assert audit.records[-1]["decision"] == "denied"
    assert audit.records[-1]["tool"] == "search_engagement_docs"


async def test_unknown_user_cannot_call_anything(make_server):
    server, audit = make_server("mallory")
    async with Client(server) as client:
        result = await client.call_tool("engagement_status", {"customer": "northwind-freight"})
    assert result.is_error
    assert audit.records[-1] == audit.records[-1] | {"user": "anonymous", "decision": "denied"}


async def test_customer_outside_scope_is_refused_without_leaking_existence(make_server):
    server, audit = make_server("priya")  # northwind-freight only
    async with Client(server) as client:
        other = await client.call_tool("engagement_status", {"customer": "lumen-health"})
        missing = await client.call_tool("engagement_status", {"customer": "does-not-exist"})
    assert other.is_error and missing.is_error
    assert "no customer 'lumen-health' available" in other.content[0].text
    assert "no customer 'does-not-exist' available" in missing.content[0].text
    assert [r["reason"] for r in audit.records[-2:]] == ["customer not in scope"] * 2


async def test_role_without_a_source_gets_not_permitted_section(make_server):
    server, _ = make_server("priya")
    async with Client(server) as client:
        out = payload(await client.call_tool("engagement_status", {"customer": "northwind-freight"}))
    assert out["sources"] == {"github": "ok", "notion": "not_permitted", "postgres": "ok"}
    assert out["notion"]["data"] is None
    assert out["complete"] is True  # complete over the sources this role may read
    assert not any("notion" in n for n in out["notes"])


async def test_account_manager_sees_docs_not_github(make_server):
    server, _ = make_server("marcus")
    async with Client(server) as client:
        out = payload(await client.call_tool("engagement_status", {"customer": "lumen-health"}))
    assert out["sources"] == {"github": "not_permitted", "notion": "ok", "postgres": "ok"}


async def test_allowed_call_is_audited_with_source_statuses(make_server):
    server, audit = make_server("georgia", faults={"github": "down"})
    async with Client(server) as client:
        await client.call_tool("engagement_status", {"customer": "northwind-freight"})
    record = audit.records[-1]
    assert record["decision"] == "allowed"
    assert record["user"] == "georgia" and record["role"] == "lead"
    assert record["sources"]["github"] == "unavailable"
    assert record["complete"] is False


async def test_search_is_scoped_to_the_callers_customers(service_factory):
    policy = AccessPolicy(
        {"account_manager": frozenset({"notion", "postgres"})},
        [{"name": "nora", "role": "account_manager", "customers": ["lumen-health"]}],
    )
    nora = policy.for_user("nora")
    svc = service_factory()
    out = await svc.search_engagement_docs(nora, "token")
    titles = [r["title"] for r in out["notion"]["data"]["results"]]
    assert titles and all(t.startswith("Lumen Health") for t in titles)
    assert out["scope"] == ["lumen-health"]


async def test_bad_arguments_are_rejected_cleanly(make_server):
    server, audit = make_server("georgia")
    async with Client(server) as client:
        days = await client.call_tool("sync_health", {"customer": "northwind-freight", "days": 365})
        since = await client.call_tool("recent_changes", {"customer": "northwind-freight", "since": "last tuesday"})
    assert days.is_error and "between 1 and 90" in days.content[0].text
    assert since.is_error and "since must be" in since.content[0].text
    assert audit.records[-1]["decision"] == "rejected"


async def test_token_verifier_accepts_known_hash_only(policy):
    verifier = HashedTokenVerifier(policy)
    token = await verifier.verify_token("demo-token-priya")
    assert token is not None and token.client_id == "priya" and token.scopes == ["engineer"]
    assert token.token == "redacted"
    assert await verifier.verify_token("demo-token-nobody") is None
    assert await verifier.verify_token("") is None


def test_access_config_rejects_unknown_role_or_source(tmp_path):
    bad = tmp_path / "a.yaml"
    bad.write_text("roles:\n  x:\n    sources: [github, jira]\nusers: []\n")
    with pytest.raises(ValueError, match="unknown sources"):
        AccessPolicy.from_yaml(bad)
    bad.write_text("roles:\n  x:\n    sources: [github]\nusers:\n  - name: a\n    role: y\n")
    with pytest.raises(ValueError, match="unknown role"):
        AccessPolicy.from_yaml(bad)


def test_hash_token_is_sha256_hex():
    assert hash_token("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
