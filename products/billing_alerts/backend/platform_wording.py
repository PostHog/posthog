"""How a billing alert reads in a platform notification, and which events its destinations hear.

Imported from `ready()`, so it stays light: no models, no billing calls. A describer runs on the send
path, so everything a message names travels on the transition.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Final

from posthog.utils import absolute_uri

from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    AnnouncedTransition,
    MessageDetail,
    SourceDescription,
)

# A billing alert announces a firing and its resolve. A failed billing call is transient, so errors
# have nothing to tell a destination.
DESTINATION_EVENT_KINDS: Final = (AlertEventKind.FIRING, AlertEventKind.RESOLVED)

EVENT_IDS_BY_KIND: Final[dict[str, str]] = {
    kind.value: f"$billing_alert_{kind.value}" for kind in DESTINATION_EVENT_KINDS
}

# Matches `metricLabel` in billingAlertDisplay.ts, so a message names the amount as the Alerts tab does.
_METRIC_LABELS: Final[dict[str, str]] = {
    "spend": "Current period spend",
    "projected_spend": "Projected period spend",
}


def alert_url() -> str:
    # pinned: the billing Alerts tab, `urls.organizationBillingSection('alerts')`.
    return absolute_uri("/organization/billing/alerts")


def usd(amount: Decimal | float) -> str:
    cents = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"${cents:,}"


def describe_transition(*, project_id: int, transition: AnnouncedTransition) -> SourceDescription:
    details: list[MessageDetail] = []
    if transition.value is not None:
        label = _METRIC_LABELS.get(str(transition.source_config.get("metric")), "Spend")
        details.append(MessageDetail(label=label, value=usd(transition.value)))
    try:
        threshold = Decimal(str(transition.condition["threshold_value"]))
    except (KeyError, InvalidOperation):
        threshold = None
    if threshold is not None and threshold.is_finite():
        details.append(MessageDetail(label="Threshold", value=usd(threshold)))
    return SourceDescription(details=tuple(details))
