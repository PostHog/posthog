"""The rollout flag and event ids of materialization failure alerts."""

from typing import Final

from products.alerts_platform.backend.facade.contracts import AlertEventKind, IncidentAction

DATA_MODELING_ALERTS_FLAG: Final = "platform-alerts-source-data-modeling"

_PREFIX: Final = "data_modeling_alert"

EVENT_IDS_BY_KIND: Final[dict[str, str]] = {
    kind.value: f"${_PREFIX}_{kind.value}"
    for kind in (AlertEventKind.FIRING, AlertEventKind.RESOLVED, AlertEventKind.ERRORED, AlertEventKind.BROKEN)
}

EVENT_IDS_BY_INCIDENT_ACTION: Final[dict[str, str]] = {
    IncidentAction.TRIGGER.value: f"${_PREFIX}_incident_opened",
    IncidentAction.RESOLVE.value: f"${_PREFIX}_incident_closed",
}
