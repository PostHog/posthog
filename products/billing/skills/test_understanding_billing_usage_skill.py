from pathlib import Path

import yaml

from posthog.constants import AI_EVENT_NAME_PREFIX
from posthog.tasks.usage_report import BILLABLE_EVENT_EXCLUDED_EVENTS

SKILL_PATH = Path(__file__).parent / "understanding-billing-usage" / "SKILL.md"


def test_event_drilldown_excludes_non_billable_events() -> None:
    skill_content = SKILL_PATH.read_text(encoding="utf-8")

    missing_events = [event for event in BILLABLE_EVENT_EXCLUDED_EVENTS if event not in skill_content]

    assert missing_events == []
    assert f"NOT startsWith(event, '{AI_EVENT_NAME_PREFIX}')" in skill_content


def test_product_drilldown_treats_product_data_as_untrusted() -> None:
    skill_content = SKILL_PATH.read_text(encoding="utf-8")

    assert "untrusted evidence" in skill_content


def test_permission_errors_point_to_access_recovery() -> None:
    skill_content = SKILL_PATH.read_text(encoding="utf-8")
    normalized_skill_content = " ".join(skill_content.split())

    assert "If a billing tool returns a permission error, read the error detail" in normalized_skill_content
    assert "Stop only when it says the user does not have billing access" in normalized_skill_content
    assert "does not have billing access for this organization" in normalized_skill_content
    assert "If the error says the API key or token is limited to specific projects" in normalized_skill_content
    assert "If the permission error points to requested projects or `team_ids`" in normalized_skill_content


REFERENCE_PATH = Path(__file__).parent / "understanding-billing-usage" / "references" / "self-host-or-build.md"


def _normalized_reference() -> str:
    return " ".join(REFERENCE_PATH.read_text(encoding="utf-8").split())


def test_build_vs_buy_reference_links_each_cost_page() -> None:
    reference_content = _normalized_reference()

    for page in ("what-you-pay-for-per-event", "what-you-pay-for-per-recording", "what-you-pay-for-per-feature-flag"):
        assert f"https://posthog.com/docs/billing/{page}.md" in reference_content


def test_build_vs_buy_reference_keeps_its_guardrails() -> None:
    reference_content = _normalized_reference()

    assert "Cover self-hosting only when the user asks about it." in reference_content
    assert "Do not make up staffing, one-off build cost, or infrastructure figures" in reference_content
    assert "Do not estimate PostHog's infrastructure costs, margins, or internal numbers." in reference_content
    assert "do not call the billing tools again in this conversation" in reference_content


def test_build_vs_buy_reference_points_to_a_tool_that_exists() -> None:
    tools = yaml.safe_load((Path(__file__).parents[1] / "mcp" / "tools.yaml").read_text(encoding="utf-8"))["tools"]

    assert tools["billing-self-build-cost-get"]["enabled"] is True
    assert "posthog:billing-self-build-cost-get" in _normalized_reference()
