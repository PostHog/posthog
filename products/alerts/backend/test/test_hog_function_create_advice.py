from typing import Any

from django.test import TestCase

from parameterized import parameterized

from products.alerts.backend.logic.destination_eligibility import STOCK_INPUT_VALUES
from products.alerts.backend.logic.hog_function_create_advice import stock_insight_alert_destination_advice
from products.alerts.backend.logic.insight_alert_destinations import (
    build_insight_alert_slack_config,
    build_insight_alert_url_config,
)
from products.alerts_platform.backend.facade.contracts import AlertDestinationData, DestinationType

ALERT_ID = "01936a2e-0000-7000-8000-0000000000aa"
SLACK_DATA: AlertDestinationData = {"type": DestinationType.SLACK, "slack_workspace_id": 1, "slack_channel_id": "C1"}
WEBHOOK_DATA: AlertDestinationData = {"type": DestinationType.WEBHOOK, "webhook_url": "https://hooks.example.com/a"}
DISCORD_DATA: AlertDestinationData = {
    "type": DestinationType.DISCORD,
    "webhook_url": "https://discord.com/api/webhooks/1/abc",
}


def _stock_payload(data: AlertDestinationData) -> dict[str, Any]:
    if data["type"] == DestinationType.SLACK:
        return build_insight_alert_slack_config(alert_id=ALERT_ID, alert_name="A", data=data).payload
    return build_insight_alert_url_config(alert_id=ALERT_ID, alert_name="A", data=data).payload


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


class TestStockInsightAlertDestinationAdvice(TestCase):
    @parameterized.expand(
        [
            ("slack", SLACK_DATA, "destinations "),
            ("webhook", WEBHOOK_DATA, "destinations/webhook "),
            ("discord", DISCORD_DATA, "destinations/webhook "),
        ]
    )
    def test_points_a_stock_destination_at_its_native_endpoint(
        self, _: str, data: AlertDestinationData, path: str
    ) -> None:
        advice = _advice(_stock_payload(data))

        assert advice is not None
        assert f"POST /api/projects/7/alerts/{ALERT_ID}/{path}" in advice

    def _with_input(self, payload: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
        return {**payload["inputs"], key: {"value": value}}

    def test_leaves_alone_a_destination_native_delivery_cannot_reproduce(self) -> None:
        slack, webhook = _stock_payload(SLACK_DATA), _stock_payload(WEBHOOK_DATA)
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
            "unknown template": _advice(slack, template_id="template-custom"),
        }

        assert cases == dict.fromkeys(cases)
