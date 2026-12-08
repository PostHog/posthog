"""Which materialization failure alerts watch one view, for the line on its page that names them."""

from collections.abc import Collection
from uuid import UUID

from posthog.models import User

from products.alerts_platform.backend.facade.api import list_alert_destinations, list_configurations
from products.alerts_platform.backend.facade.contracts import DestinationType, SourceKind, StoredAlertDestination
from products.data_modeling.backend.alerts.source_config import MAX_ALERTS_PER_TEAM, matches_scope
from products.data_modeling.backend.facade.contracts import CoveringAlert


def covering_alerts(
    *, team_id: int, organization_id: UUID, saved_query_id: str, tags: Collection[str]
) -> tuple[CoveringAlert, ...]:
    """The enabled alerts whose scope matches the view, left out when their creator can no longer send."""
    page = list_configurations(
        team_id=team_id, source_kinds=[SourceKind.DATA_MODELING.value], limit=MAX_ALERTS_PER_TEAM, offset=0
    )
    matching = [
        configuration
        for configuration in page.configurations
        if configuration.enabled and matches_scope(configuration.source_config, saved_query_id, tags)
    ]
    active_creators = set(
        User.objects.filter(
            id__in={configuration.created_by_id for configuration in matching},
            is_active=True,
            organization_membership__organization_id=organization_id,
        ).values_list("id", flat=True)
    )
    return tuple(
        CoveringAlert(
            id=configuration.id,
            name=configuration.name,
            destinations=_destination_names(team_id, configuration.id),
        )
        for configuration in matching
        if configuration.created_by_id in active_creators
    )


def _destination_names(team_id: int, configuration_id: UUID) -> tuple[str, ...]:
    return tuple(
        _destination_name(destination)
        for destination in list_alert_destinations(team_id=team_id, configuration_id=configuration_id)
        if destination.enabled
    )


def _destination_name(destination: StoredAlertDestination) -> str:
    channel = destination.data.get("slack_channel_name")
    if destination.data["type"] == DestinationType.SLACK and channel:
        return f"#{channel.lstrip('#')}"
    return str(DestinationType(destination.data["type"]).label)
