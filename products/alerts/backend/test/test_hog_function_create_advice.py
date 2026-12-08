from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.alerts.backend.logic.destination_configs import destination_filter
from products.alerts.backend.logic.destination_eligibility import STOCK_INPUT_VALUES
from products.alerts.backend.logic.hog_function_create_advice import stock_insight_alert_destination_advice
from products.alerts.backend.logic.insight_alert_destinations import (
    ALERT_WEBHOOK_BODY,
    build_insight_alert_slack_config,
)
from products.alerts_platform.backend.facade.contracts import AlertDestinationData, DestinationType

ALERT_ID = "01936a2e-0000-7000-8000-0000000000aa"
SLACK_DATA: AlertDestinationData = {"type": DestinationType.SLACK, "slack_workspace_id": 1, "slack_channel_id": "C1"}
FILTERS = destination_filter(ALERT_ID, "$insight_alert_firing")
SLACK = build_insight_alert_slack_config(alert_id=ALERT_ID, alert_name="A", data=SLACK_DATA).payload
WEBHOOK: dict[str, Any] = {
    "template_id": "template-webhook",
    "filters": FILTERS,
    "inputs": {"url": {"value": "https://hooks.example.com/a"}, "body": {"value": ALERT_WEBHOOK_BODY}},
}
DISCORD: dict[str, Any] = {
    "template_id": "template-discord",
    "filters": FILTERS,
    "inputs": {
        "webhookUrl": {"value": "https://discord.com/api/webhooks/1/abc"},
        "content": {"value": STOCK_INPUT_VALUES["template-discord"]["content"][0]},
    },
}
PAGERDUTY: dict[str, Any] = {
    "template_id": "template-pagerduty",
    "filters": FILTERS,
    "inputs": {"routing_key": {"value": "a" * 32}, "severity": {"value": "critical"}, "region": {"value": "us"}},
}


def _advice(payload: dict[str, Any], **overrides: Any) -> str | None:
    payload = {**payload, **overrides}
    return stock_insight_alert_destination_advice(
        team_id=7,
        template_id=payload["template_id"],
        inputs=payload["inputs"],
        filters=payload["filters"],
        masking=payload.get("masking"),
        mappings=payload.get("mappings"),
    )


class TestStockInsightAlertDestinationAdvice(SimpleTestCase):
    @parameterized.expand(
        [
            ("slack", SLACK, "destinations "),
            ("webhook", WEBHOOK, "destinations/webhook "),
            ("discord", DISCORD, "destinations/webhook "),
        ]
    )
    def test_points_a_stock_destination_at_its_native_endpoint(
        self, _: str, payload: dict[str, Any], path: str
    ) -> None:
        advice = _advice(payload)

        assert advice is not None
        assert f"POST /api/projects/7/alerts/{ALERT_ID}/{path}" in advice

    def _with_input(self, payload: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
        return {**payload["inputs"], key: {"value": value}}

    def test_leaves_alone_a_destination_native_delivery_cannot_reproduce(self) -> None:
        slack, webhook = SLACK, WEBHOOK
        other_alert_filters = {
            **slack["filters"],
            "properties": [{"key": "alert_id", "value": ALERT_ID, "operator": "is_not", "type": "event"}],
        }
        cases: dict[str, str | None] = {
            "customized message": _advice(slack, inputs=self._with_input(slack, "text", "Our own words")),
            "template's {event, person} body": _advice(
                webhook, inputs=self._with_input(webhook, "body", STOCK_INPUT_VALUES["template-webhook"]["body"][1])
            ),
            "no body": _advice(webhook, inputs={"url": {"value": "https://hooks.example.com/a"}}),
            "masking": _advice(slack, masking={"ttl": 60, "hash": "{person.id}", "threshold": 1}),
            "unbound alert filter": _advice(slack, filters=other_alert_filters),
            "no alert filter": _advice(slack, filters={**slack["filters"], "properties": []}),
            "narrower filter": _advice(
                slack,
                filters={
                    **slack["filters"],
                    "properties": [*slack["filters"]["properties"], {"key": "breaches", "value": "x", "type": "event"}],
                },
            ),
            "other event": _advice(slack, filters={**slack["filters"], "events": [{"id": "$pageview"}]}),
            "per-event restriction": _advice(
                slack,
                filters={
                    **slack["filters"],
                    "events": [{"id": "$insight_alert_firing", "properties": [{"key": "breaches", "value": "x"}]}],
                },
            ),
            "pagerduty on the firing event": _advice(PAGERDUTY),
            "filter group": _advice(
                slack, filters={**slack["filters"], "filter_group": {"type": "AND", "values": [1]}}
            ),
            "oversized url": _advice(
                webhook, inputs={**webhook["inputs"], "url": {"value": "https://hooks.example.com/" + "a" * 3000}}
            ),
            "unknown template": _advice(slack, template_id="template-custom"),
        }

        assert cases == dict.fromkeys(cases)
