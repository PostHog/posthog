"""Slack and PagerDuty destinations for insight alerts.

The alert UI builds these from the `insight-alert-firing` Slack sub-template in
frontend/src/scenes/hog-functions/sub-templates/sub-templates.ts. The blocks here mirror that
entry, so a destination attached through the API posts the same message as one attached in the
UI — same chart, same buttons, same snooze menu. Keep the two in step.
"""

from __future__ import annotations

from typing import Any, Final

from products.alerts.backend.facade.contracts import (
    INSIGHT_ALERT_INCIDENT_CLOSED_EVENT,
    INSIGHT_ALERT_INCIDENT_OPENED_EVENT,
)
from products.alerts.backend.logic.destination_configs import (
    DESTINATION_SPECS,
    build_alert_destination_config,
    clip_hog_function_name,
    destination_filter,
    url_hostname,
)
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationConfig,
    AlertDestinationData,
    AlertDestinationValidationError,
    DestinationType,
    EventKindSpec,
    IncidentAction,
)
from products.cdp.backend.facade.models import HogFunctionTemplate
from products.cdp.backend.internal_events import LEGACY_INSIGHT_ALERT_EVENT

SLACK_TEMPLATE_ID: Final = DESTINATION_SPECS[DestinationType.SLACK].template_id

# A hog template that is a single {…} expression resolves to the expression's raw value, so this
# string becomes a whole block: a chart of the alerted insight when the anomaly investigation
# rendered one (`insight_chart_url` set by investigate_anomaly_activity), otherwise the plain
# divider — Slack has no way to omit a block conditionally, and an image block with an empty URL
# fails the send.
INSIGHT_CHART_BLOCK: Final = "{event.properties.insight_chart_url ? {'type': 'image', 'image_url': event.properties.insight_chart_url, 'alt_text': 'Insight chart'} : {'type': 'divider'}}"

# Points to the anomaly investigation notebook when present, otherwise falls back to the alert
# page (Slack can't conditionally hide a button, so the one button does double duty).
_PRIMARY_BUTTON_URL: Final = (
    "{event.properties.investigation_notebook_url ? event.properties.investigation_notebook_url : "
    "concat(project.url, '/insights/', event.properties.insight_id, '/alerts?alert_id=', "
    "event.properties.alert_id, '&utm_source=alert&utm_campaign=alert_check_firing&utm_medium=slack')}"
)

_SNOOZE_OPTIONS: Final = (
    ("For 1 hour", "1h"),
    ("For 6 hours", "6h"),
    ("For 1 day", "1d"),
    ("For 1 week", "1w"),
    ("Pick a date & time…", "custom"),
)


def snooze_select(alert_id: str) -> dict[str, Any]:
    """The snooze menu of an insight alert's Slack message, which the Slack app's snooze handler reads.

    The stock template passes a Hog placeholder for the id, and a native message passes the id itself.
    """
    return {
        "action_id": "insight_alert_snooze",
        "placeholder": {"text": "Snooze…", "type": "plain_text"},
        "options": [
            {"text": {"text": label, "type": "plain_text"}, "value": f"{alert_id}|{duration}"}
            for label, duration in _SNOOZE_OPTIONS
        ],
        "type": "static_select",
    }


def _slack_blocks(
    *,
    chart: Any,
    alert_id: str,
    primary_url: str,
    primary_label: str,
    insight_url: str | None,
) -> list[Any]:
    """The chart and the action row. Every argument is required, because a caller that renders a
    real message cannot inherit a Hog template expression as a default — see `hog_slack_blocks`."""
    elements: list[Any] = [
        {
            "url": primary_url,
            "text": {
                "text": primary_label,
                "type": "plain_text",
            },
            "type": "button",
        },
    ]
    # Without a short id the button would point at `/insights/None`, so the message drops it.
    if insight_url is not None:
        elements.append(
            {
                "url": insight_url,
                "text": {"text": "📊 View insight", "type": "plain_text"},
                "type": "button",
            }
        )
    elements.append(snooze_select(alert_id))
    return [
        chart,
        {
            "type": "actions",
            # A datetimepicker element carries no value, unlike a select option, so the alert id
            # in the block_id is the only way the snooze action can identify its alert.
            "block_id": f"insight_alert_snooze:{alert_id}",
            "elements": elements,
        },
    ]


def hog_slack_blocks() -> list[Any]:
    """The blocks a HogFunction destination stores, where each field is a Hog template expression
    the destination resolves per event."""
    return _slack_blocks(
        chart=INSIGHT_CHART_BLOCK,
        alert_id="{event.properties.alert_id}",
        primary_url=_PRIMARY_BUTTON_URL,
        primary_label="{event.properties.investigation_notebook_url ? '🔎 View investigation' : '🔎 View alert'}",
        insight_url="{project.url}/insights/{event.properties.insight_id}?utm_source=alert&utm_campaign=alert_check_firing&utm_medium=slack",
    )


def _slack_attachments(
    *,
    heading_prefix: str,
    alert_name: str,
    alert_url: str,
    project_name: str | None,
    project_url: str,
    details: Any,
    timing: Any,
    tags: Any,
    fallback: str,
    blocks: list[Any],
) -> list[Any]:
    """The alert card. Every argument is required, for the reason given on `_slack_blocks`."""
    project_blocks: list[Any] = []
    # A link whose text is empty renders as a bare stub, so a nameless project drops the line.
    if project_name:
        project_blocks.append(
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [
                            {"type": "text", "text": "📁 Project: "},
                            {"type": "link", "url": project_url, "text": project_name},
                        ],
                    }
                ],
            }
        )
    return [
        {
            "color": "#D97706",
            "fallback": fallback,
            "blocks": [
                {
                    "type": "rich_text",
                    "elements": [
                        {
                            "type": "rich_text_section",
                            "elements": [
                                {
                                    "type": "text",
                                    "text": heading_prefix,
                                    "style": {"bold": True},
                                },
                                {
                                    "type": "link",
                                    "url": alert_url,
                                    "text": alert_name,
                                    "style": {"bold": True},
                                },
                                {"type": "text", "text": "’ triggered", "style": {"bold": True}},
                            ],
                        }
                    ],
                },
                *project_blocks,
                details,
                timing,
                tags,
            ],
        },
        {"blocks": blocks},
    ]


def hog_slack_attachments() -> list[Any]:
    """The attachments a HogFunction destination stores, where each field is a Hog template
    expression the destination resolves per event."""
    return _slack_attachments(
        heading_prefix="{concat('⚠️ ', event.properties.slack_alert_type == 'Anomaly detected' ? 'Anomaly alert' : 'Insight alert', ' ‘')}",
        alert_name="{event.properties.alert_name}",
        alert_url="{project.url}/insights/{event.properties.insight_id}/alerts?alert_id={event.properties.alert_id}",
        project_name="{project.name}",
        project_url="{project.url}",
        details="{event.properties.slack_alert_details ?? {'type': 'section', 'text': {'type': 'plain_text', 'text': substring(event.properties.breaches, 1, 3000)}}}",
        timing="{event.properties.slack_alert_timing ?? {'type': 'context', 'elements': [{'type': 'plain_text', 'text': event.timestamp}]}}",
        tags="{event.properties.slack_alert_tags ?? {'type': 'divider'}}",
        fallback="{concat(event.properties.slack_alert_type == 'Anomaly detected' ? 'Anomaly alert' : 'Insight alert', ' ‘', event.properties.alert_name, '’ triggered')}",
        blocks=hog_slack_blocks(),
    )


def build_insight_alert_slack_config(
    *, alert_id: str, alert_name: str | None, data: AlertDestinationData
) -> AlertDestinationConfig:
    channel_name = data.get("slack_channel_name") or "channel"
    return AlertDestinationConfig(
        payload={
            "type": "internal_destination",
            "enabled": True,
            "filters": destination_filter(alert_id, LEGACY_INSIGHT_ALERT_EVENT),
            "name": clip_hog_function_name(f"{alert_name or 'Alert'}: Slack #{channel_name}"),
            "template_id": SLACK_TEMPLATE_ID,
            "inputs": {
                "blocks": {"value": []},
                "attachments": {"value": hog_slack_attachments()},
                "text": {"value": ""},
                "slack_workspace": {"value": data["slack_workspace_id"]},
                "channel": {"value": data["slack_channel_id"]},
            },
        },
    )


# The messages the alert UI's `insight-alert-firing` sub-templates send, so a destination added through
# the API posts what one added in the UI did.
_DISCORD_CONTENT: Final = (
    "**Alert '{event.properties.alert_name}' firing** for insight '{event.properties.insight_name}'\n"
    "{event.properties.breaches}\n"
    "{project.url}/insights/{event.properties.insight_id}/alerts?alert_id={event.properties.alert_id}"
)
_TEAMS_TEXT: Final = (
    "**Alert '{event.properties.alert_name}' firing** for insight '{event.properties.insight_name}'\n\n"
    "{event.properties.breaches}\n\n"
    "[View alert]({project.url}/insights/{event.properties.insight_id}/alerts?alert_id={event.properties.alert_id})"
)
ALERT_WEBHOOK_BODY: Final = {
    "alert_name": "{event.properties.alert_name}",
    "insight_name": "{event.properties.insight_name}",
    "breaches": "{event.properties.breaches}",
    "insight_url": "{project.url}/insights/{event.properties.insight_id}",
    "alert_url": "{project.url}/insights/{event.properties.insight_id}/alerts?alert_id={event.properties.alert_id}",
}


def build_insight_alert_url_config(
    *, alert_id: str, alert_name: str | None, data: AlertDestinationData
) -> AlertDestinationConfig:
    """A Discord, Microsoft Teams or webhook destination that hears the alert's firings."""
    destination_type = data["type"]
    url = data["webhook_url"]
    inputs: dict[str, Any]
    if destination_type == DestinationType.DISCORD:
        label, inputs = "Discord", {"content": {"value": _DISCORD_CONTENT}, "webhookUrl": {"value": url}}
    elif destination_type == DestinationType.TEAMS:
        label, inputs = "Microsoft Teams", {"text": {"value": _TEAMS_TEXT}, "webhookUrl": {"value": url}}
    else:
        label = f"Webhook {url_hostname(url)}"
        inputs = {"url": {"value": url}, "body": {"value": ALERT_WEBHOOK_BODY}}
        # An added header usually holds a credential, which the template's secret input encrypts and masks.
        if headers := data.get("webhook_headers"):
            inputs["secret_headers"] = {"value": headers}
    spec = DESTINATION_SPECS[destination_type]
    return AlertDestinationConfig(
        payload={
            "type": "internal_destination",
            "enabled": True,
            "filters": destination_filter(alert_id, LEGACY_INSIGHT_ALERT_EVENT),
            "name": clip_hog_function_name(f"{alert_name or 'Alert'}: {label}"),
            "template_id": spec.template_id,
            "inputs_schema": with_secret_inputs(spec.template_id, spec.address_input_keys),
            "inputs": inputs,
        },
    )


def with_secret_inputs(template_id: str, keys: frozenset[str]) -> list[dict[str, Any]]:
    """The template's inputs with the URL marked secret, so the HogFunction stores it encrypted and the
    HogFunction API masks it. The URL's path is the channel's credential."""
    template = (
        HogFunctionTemplate.objects.filter(template_id=template_id).values_list("inputs_schema", flat=True).first()
    )
    return [{**schema, "secret": True} if schema.get("key") in keys else schema for schema in (template or [])]


_ALERT_URL: Final = "{project.url}/insights/{event.properties.insight_id}/alerts?alert_id={event.properties.alert_id}"
_PRODUCT_LABEL: Final = "insight alert"

# Only the platform emits these events, so a PagerDuty destination pages only while the platform owns the alert.
INSIGHT_INCIDENT_EVENT_KINDS: Final[tuple[EventKindSpec, ...]] = (
    EventKindSpec(
        event_id=INSIGHT_ALERT_INCIDENT_OPENED_EVENT,
        display_kind="incident opened",
        header="Insight alert '{event.properties.alert_name}' is firing",
        details=(
            ("Breaches", "{event.properties.breaches}"),
            ("Insight", "{event.properties.insight_name}"),
        ),
        primary_action_url=_ALERT_URL,
        primary_action_label="View alert",
        webhook_body={},
        product_label=_PRODUCT_LABEL,
        incident_action=IncidentAction.TRIGGER,
    ),
    EventKindSpec(
        event_id=INSIGHT_ALERT_INCIDENT_CLOSED_EVENT,
        display_kind="incident closed",
        header="Insight alert '{event.properties.alert_name}' stopped firing",
        details=(("Insight", "{event.properties.insight_name}"),),
        primary_action_url=_ALERT_URL,
        primary_action_label="View alert",
        webhook_body={},
        product_label=_PRODUCT_LABEL,
        incident_action=IncidentAction.RESOLVE,
    ),
)


def build_insight_alert_pagerduty_configs(
    *, alert_id: str, alert_name: str | None, data: AlertDestinationData
) -> list[AlertDestinationConfig]:
    """One HogFunction per incident event, so the trigger and its resolve share a deduplication key."""
    return [
        build_alert_destination_config(
            spec=spec, alert_id=alert_id, alert_name=alert_name or "Alert", data=data, slack_context_elements=()
        )
        for spec in INSIGHT_INCIDENT_EVENT_KINDS
    ]


def build_insight_alert_destination_configs(
    *, alert_id: str, alert_name: str | None, data: AlertDestinationData
) -> list[AlertDestinationConfig]:
    """What the insight destination route for `data`'s type creates."""
    destination_type = DestinationType(data["type"])
    if destination_type == DestinationType.SLACK:
        return [build_insight_alert_slack_config(alert_id=alert_id, alert_name=alert_name, data=data)]
    if destination_type in (DestinationType.WEBHOOK, DestinationType.DISCORD, DestinationType.TEAMS):
        return [build_insight_alert_url_config(alert_id=alert_id, alert_name=alert_name, data=data)]
    if destination_type == DestinationType.PAGERDUTY:
        return build_insight_alert_pagerduty_configs(alert_id=alert_id, alert_name=alert_name, data=data)
    raise AlertDestinationValidationError(f"Insight alerts have no {destination_type} destination.", field="type")
