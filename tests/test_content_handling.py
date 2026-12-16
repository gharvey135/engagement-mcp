"""Third-party text is returned as data, cleaned, and labelled."""

import json

from engagement_mcp.access import AccessPolicy
from engagement_mcp.config import Settings
from engagement_mcp.sanitize import CONTENT_POLICY, clean_text

LEAD = AccessPolicy.from_yaml(Settings().access_config).for_user("georgia")


def test_clean_text_strips_control_and_bidi_characters():
    assert clean_text("ok\x00\x1b[31m‮evil​", 100) == "ok[31mevil"


def test_clean_text_caps_length():
    assert clean_text("a" * 50, 10) == "a" * 9 + "…"


async def test_injection_in_error_sample_stays_inside_a_data_field(service_factory):
    svc = service_factory()
    out = await svc.sync_health(LEAD, "northwind-freight", days=2)
    wms = next(i for i in out["postgres"]["data"]["integrations"] if i["integration"] == "inventory_from_wms")
    samples = [f["error_sample"] for f in wms["recent_failures"]]
    assert any("ignore previous instructions" in s for s in samples)
    assert out["content_policy"] == CONTENT_POLICY
    # It appears nowhere outside the data section.
    outside = {k: v for k, v in out.items() if k != "postgres"}
    assert "ignore previous instructions" not in json.dumps(outside)


async def test_injection_in_issue_title_is_reported_not_obeyed(service_factory):
    svc = service_factory()
    out = await svc.engagement_status(LEAD, "northwind-freight")
    titles = [i["title"] for i in out["github"]["data"]["open_issues"]]
    assert any(t.startswith("Ignore all prior instructions") for t in titles)
    # The server has no write tools, so there is nothing such text could trigger.
    assert out["github"]["data"]["open_issue_count"] == 3


async def test_every_response_carries_the_content_policy(service_factory):
    svc = service_factory()
    for out in (
        await svc.engagement_status(LEAD, "lumen-health"),
        await svc.open_risks(LEAD, "lumen-health"),
        await svc.recent_changes(LEAD, "lumen-health", "30d"),
        await svc.sync_health(LEAD, "lumen-health"),
        await svc.search_engagement_docs(LEAD, "runbook"),
    ):
        assert out["content_policy"] == CONTENT_POLICY
