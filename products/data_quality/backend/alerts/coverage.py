"""Which data quality alerts would send a given check's failures, for the line on the check's form."""

from uuid import UUID

from posthog.models import Team

from products.alerts_platform.backend.facade.api import list_alert_destinations, list_configurations
from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    DestinationType,
    PlatformAlertReader,
    SourceKind,
)

from ..facade.contracts import AlertDestinationSummary, CoveringAlert
from ..models import DataQualityCheck
from .source_config import CHECK_FIELDS, MAX_ALERTS_PER_TEAM, creator_access, watches


def covering_alerts(team_id: int, *, check_id: str, reader: PlatformAlertReader) -> tuple[CoveringAlert, ...]:
    """The enabled alerts the reader may read that watch the check and whose creator can still see it."""
    team = Team.objects.get(id=team_id)
    check = DataQualityCheck.objects.for_team(team_id).only(*CHECK_FIELDS).get(id=check_id)
    configurations = [
        configuration
        for configuration in list_configurations(
            team_id=team.pk,
            source_kinds=[SourceKind.DATA_QUALITY.value],
            limit=MAX_ALERTS_PER_TEAM,
            offset=0,
            reader=reader,
        ).configurations
        if configuration.enabled
        and watches(configuration.source_config, check_id=str(check.id), tags=check.tags or [], severity=check.severity)
    ]
    access = creator_access(team, {configuration.created_by_id for configuration in configurations}, [check])
    return tuple(
        CoveringAlert(
            id=str(configuration.id),
            name=configuration.name,
            destinations=_failure_destinations(team.pk, configuration.id),
        )
        for configuration in configurations
        if configuration.created_by_id is not None
        and str(check.id) in access.visible.get(configuration.created_by_id, frozenset())
    )


def _failure_destinations(team_id: int, configuration_id: UUID) -> tuple[AlertDestinationSummary, ...]:
    return tuple(
        AlertDestinationSummary(type=destination.data["type"], name=destination.data.get("slack_channel_name", ""))
        for destination in list_alert_destinations(team_id=team_id, configuration_id=configuration_id)
        if destination.enabled
        and (destination.data["type"] == DestinationType.PAGERDUTY or AlertEventKind.FIRING in destination.event_kinds)
    )
