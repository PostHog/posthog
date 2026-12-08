"""Which data quality alerts would send a given check's failures, for the line on the check's form."""

from collections.abc import Iterable
from uuid import UUID

from posthog.models import User

from products.alerts_platform.backend.facade.api import list_alert_destinations, list_configurations
from products.alerts_platform.backend.facade.contracts import SourceKind

from ..facade.contracts import AlertDestinationSummary, CoveringAlert
from .source_config import MAX_ALERTS_PER_TEAM, watches


def covering_alerts(team_id: int, *, check_id: str, tags: Iterable[str], severity: str) -> tuple[CoveringAlert, ...]:
    """The enabled alerts whose scope matches the check, leaving out those whose creator is inactive."""
    configurations = [
        configuration
        for configuration in list_configurations(
            team_id=team_id, source_kinds=[SourceKind.DATA_QUALITY.value], limit=MAX_ALERTS_PER_TEAM, offset=0
        ).configurations
        if configuration.enabled
        and watches(configuration.source_config, check_id=check_id, tags=tags, severity=severity)
    ]
    active_creators = set(
        User.objects.filter(
            id__in={configuration.created_by_id for configuration in configurations}, is_active=True
        ).values_list("id", flat=True)
    )
    return tuple(
        CoveringAlert(
            id=str(configuration.id),
            name=configuration.name,
            destinations=_destinations(team_id, configuration.id),
        )
        for configuration in configurations
        if configuration.created_by_id in active_creators
    )


def _destinations(team_id: int, configuration_id: UUID) -> tuple[AlertDestinationSummary, ...]:
    return tuple(
        AlertDestinationSummary(type=destination.data["type"], name=destination.data.get("slack_channel_name", ""))
        for destination in list_alert_destinations(team_id=team_id, configuration_id=configuration_id)
        if destination.enabled
    )
