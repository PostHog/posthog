"""Advice for a HogFunction created through the generic API as a stock insight alert destination.

Such a destination has a native equivalent on the alert API, so the create points the caller there.
"Stock" is what `destination_conversion` reads as stock, so the advice and the conversion agree.
"""

from __future__ import annotations

from typing import Any, Final
from uuid import UUID

from products.alerts.backend.facade.contracts import INSIGHT_ALERT_EVENT_IDS
from products.alerts.backend.logic.destination_configs import SPEC_BY_TEMPLATE_ID, WebhookDestination, input_value
from products.alerts.backend.logic.destination_eligibility import unsaved_hold_backs
from products.alerts.backend.logic.insight_alert_destinations import ALERT_WEBHOOK_BODY
from products.alerts_platform.backend.facade.contracts import DestinationType

_NATIVE_PATH_BY_TYPE: Final[dict[DestinationType, str]] = {
    DestinationType.SLACK: "destinations",
    DestinationType.WEBHOOK: "destinations/webhook",
    DestinationType.DISCORD: "destinations/webhook",
    DestinationType.TEAMS: "destinations/webhook",
}
# Filter keys that select nothing beyond the alert's events, so a native row sends the same firings.
_UNRESTRICTING_FILTER_KEYS: Final = frozenset(
    {"source", "events", "properties", "bytecode", "transpiled", "bytecode_error", "bytecode_contract"}
)
_UNRESTRICTING_EVENT_KEYS: Final = frozenset({"id", "type", "name", "order"})
# Longer than any provider's webhook URL. Skipping the advice keeps an oversized URL out of the parser's cache.
_MAX_ADDRESS_LENGTH: Final = 2048


def stock_insight_alert_destination_advice(
    *,
    team_id: int,
    template_id: str | None,
    inputs: dict[str, Any],
    filters: dict[str, Any],
    masking: dict[str, Any] | None,
    mappings: list[Any] | None,
) -> str | None:
    """A pointer to the native endpoint when this create is a stock destination of one insight alert, or None."""
    spec = SPEC_BY_TEMPLATE_ID.get(template_id or "")
    alert_id = _bound_alert_id(filters)
    # Native PagerDuty listens on the incident events, so a firing-event PagerDuty function has no equivalent.
    if spec is None or spec.type not in _NATIVE_PATH_BY_TYPE or alert_id is None:
        return None
    if any(len(str(input_value(inputs, key) or "")) > _MAX_ADDRESS_LENGTH for key in spec.address_input_keys):
        return None
    # A refused address is left out too, because the native endpoint refuses it as well.
    if unsaved_hold_backs(
        template_id=spec.template_id,
        inputs=inputs,
        masking=masking,
        mappings=mappings,
        allowed_event_ids=INSIGHT_ALERT_EVENT_IDS,
    ):
        return None
    # The template's {event, person} body is stock, but native delivery sends only the alert body.
    if spec.template_id == WebhookDestination.template_id and input_value(inputs, "body") != ALERT_WEBHOOK_BODY:
        return None
    return (
        f"This {spec.type.label} destination was created. It sends the standard insight alert message, which the "
        "alert can send itself. Next time, create it with "
        f"POST /api/projects/{team_id}/alerts/{alert_id}/{_NATIVE_PATH_BY_TYPE[spec.type]}. To move this one, "
        "delete this function first, then POST there, because the alert refuses a second destination at the same "
        "address. This endpoint may refuse such destinations in the future."
    )


def _bound_alert_id(filters: dict[str, Any]) -> str | None:
    if any(value for key, value in filters.items() if key not in _UNRESTRICTING_FILTER_KEYS):
        return None
    events = filters.get("events") or []
    if not events or not all(
        isinstance(event, dict)
        and event.get("id") in INSIGHT_ALERT_EVENT_IDS
        and not any(value for key, value in event.items() if key not in _UNRESTRICTING_EVENT_KEYS)
        for event in events
    ):
        return None
    # Only an exact match on one alert id has a native equivalent. Any other property narrows the firings.
    properties = filters.get("properties") or []
    if len(properties) != 1:
        return None
    alert_filter = properties[0]
    if not isinstance(alert_filter, dict) or alert_filter.get("key") != "alert_id":
        return None
    value = alert_filter.get("value")
    if alert_filter.get("operator", "exact") != "exact" or not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None
