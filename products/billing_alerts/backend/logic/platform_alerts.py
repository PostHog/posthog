"""Billing alerts as organization alerts on the alerts platform.

The platform row is the whole alert: its settings, its schedule, its mute and its history. Its
destinations are `AlertDestination` rows under its home team, the project that runs its checks.
The caller checks that its user may write the organization's alerts.
"""

from collections import defaultdict
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final
from uuid import UUID

from django.db import transaction
from django.db.models import Case, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from pydantic import ValidationError

from posthog.integrations import IntegrationManager
from posthog.models.team.team import Team

from products.alerts_platform.backend.facade import api as platform_api
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationData,
    AlertEventKind,
    DestinationType,
    InvalidPlatformAlertEdit,
    NewAlertDestination,
    OrganizationAlertSettings,
    PlatformAlertConfigurationView,
    PlatformAlertEvents,
    SourceKind,
    StoredAlertDestination,
)
from products.billing_alerts.backend.facade.contracts import (
    BillingAlert,
    BillingAlertCheck,
    BillingAlertCheckFailed,
    BillingAlertDestination,
    BillingAlertDestinationChanges,
    BillingAlertDestinationRefused,
    BillingAlertHomeTeamUnavailable,
    BillingAlertNewDestination,
    BillingAlertNotFound,
    BillingAlertPage,
    BillingAlertWrite,
    threshold_of,
)
from products.billing_alerts.backend.logic.evaluator import BillingAlertEvaluationError
from products.billing_alerts.backend.platform_source_config import BillingPlatformAlertConfig
from products.billing_alerts.backend.platform_source_cycle import check_alert_now

SOURCE_KIND: Final = SourceKind.BILLING
# A billing alert announces a firing and its resolve. A failed billing call is transient, so errors
# have nothing to tell a destination.
DESTINATION_EVENT_KINDS: Final = (AlertEventKind.FIRING, AlertEventKind.RESOLVED)
MAX_DESTINATIONS_PER_ALERT: Final = 5
EVENTS_LOOKBACK: Final = timedelta(days=30)


def _home_team_for_organization(organization_id: UUID, preferred_team_id: int | None) -> int:
    """The user's current project when it is in the organization, else the organization's oldest."""
    # A child environment's alerts live on its parent project, which the platform reads them back under.
    team_id = (
        Team.objects.filter(organization_id=organization_id)
        .order_by(Case(When(id=preferred_team_id, then=0), default=1), "id")
        .values_list(Coalesce("parent_team_id", "id"), flat=True)
        .first()
    )
    if team_id is None:
        raise BillingAlertHomeTeamUnavailable("This organization has no project to run billing alerts.")
    return team_id


def _source_config(metric: str, threshold_value: Decimal) -> dict:
    # A string keeps the decimal exact in JSON.
    return {"metric": metric, "condition": {"threshold_value": str(threshold_value)}}


def _changed(current: OrganizationAlertSettings, write: BillingAlertWrite) -> OrganizationAlertSettings:
    if (write.metric is None or write.threshold_value is None) and not _readable(current.source_config):
        raise InvalidPlatformAlertEdit("threshold_value", "Set both the metric and the threshold to repair this alert.")
    return OrganizationAlertSettings(
        name=write.name if write.name is not None else current.name,
        enabled=write.enabled if write.enabled is not None else current.enabled,
        source_config=_source_config(
            write.metric if write.metric is not None else current.source_config["metric"],
            write.threshold_value if write.threshold_value is not None else threshold_of(current.source_config),
        ),
    )


def _readable(source_config: dict) -> bool:
    try:
        BillingPlatformAlertConfig.model_validate(source_config)
    except ValidationError:
        return False
    return True


def _destination_data(destination: BillingAlertNewDestination) -> AlertDestinationData:
    data = AlertDestinationData(type=destination.type)
    for field in ("slack_workspace_id", "slack_channel_id", "slack_channel_name", "webhook_url"):
        value = getattr(destination, field)
        if value is not None:
            data[field] = value
    return data


def _apply_destination_changes(
    team_id: int, configuration_id: UUID, changes: BillingAlertDestinationChanges, *, new: bool = False
) -> None:
    if changes.delete:
        platform_api.delete_alert_destinations(
            team_id=team_id, configuration_id=configuration_id, destination_ids=changes.delete
        )
    if not changes.create:
        return
    # A Slack destination sends through an integration, which belongs to one project: the alert's home.
    slack_ids = [
        destination.slack_workspace_id
        for destination in changes.create
        if destination.type == DestinationType.SLACK and destination.slack_workspace_id is not None
    ]
    if slack_ids and len(IntegrationManager.slack.oauth.get_many(team_id, slack_ids)) != len(set(slack_ids)):
        raise BillingAlertDestinationRefused("Pick a Slack workspace connected to the alert's project.")
    existing = (
        0 if new else len(platform_api.list_alert_destinations(team_id=team_id, configuration_id=configuration_id))
    )
    if existing + len(changes.create) > MAX_DESTINATIONS_PER_ALERT:
        raise BillingAlertDestinationRefused(
            f"A billing alert can have up to {MAX_DESTINATIONS_PER_ALERT} destinations. Remove one to add another."
        )
    platform_api.create_alert_destinations(
        team_id=team_id,
        configuration_id=configuration_id,
        destinations=tuple(
            NewAlertDestination(data=_destination_data(destination), event_kinds=DESTINATION_EVENT_KINDS)
            for destination in changes.create
        ),
    )


def create_alert(
    *,
    organization_id: UUID,
    preferred_team_id: int | None,
    name: str,
    enabled: bool,
    metric: str,
    threshold_value: Decimal,
    destinations: Sequence[BillingAlertNewDestination],
    created_by_id: int,
) -> BillingAlert:
    """Creates the alert and its destinations, all or none. Its home is the user's current project
    when that is in the organization."""
    home_team_id = _home_team_for_organization(organization_id, preferred_team_id)
    with transaction.atomic():
        configuration = platform_api.create_organization_configuration(
            organization_id=organization_id,
            team_id=home_team_id,
            source_kind=SOURCE_KIND,
            settings=OrganizationAlertSettings(
                name=name, enabled=enabled, source_config=_source_config(metric, threshold_value)
            ),
            created_by_id=created_by_id,
        )
        _apply_destination_changes(
            home_team_id, configuration.id, BillingAlertDestinationChanges(create=tuple(destinations)), new=True
        )
    return _with_destination_types_of_team(home_team_id, configuration)


def list_alerts(*, organization_id: UUID, limit: int, offset: int) -> BillingAlertPage:
    page = platform_api.list_organization_configurations(
        organization_id=organization_id, source_kind=SOURCE_KIND, limit=limit, offset=offset
    )
    return BillingAlertPage(alerts=_with_destination_types(organization_id, page.configurations), total=page.total)


def get_alert(*, organization_id: UUID, alert_id: UUID) -> BillingAlert:
    home_team_id = _home_team_id(organization_id, alert_id)
    return _with_destination_types_of_team(home_team_id, _configuration(home_team_id, alert_id))


def update_alert(
    *,
    organization_id: UUID,
    alert_id: UUID,
    write: BillingAlertWrite,
    destination_changes: BillingAlertDestinationChanges,
) -> BillingAlert:
    """Applies a partial update and its destination changes, all or none."""
    home_team_id = _home_team_id(organization_id, alert_id)
    with transaction.atomic():
        updated = platform_api.update_organization_configuration(
            organization_id=organization_id,
            source_kind=SOURCE_KIND,
            configuration_id=alert_id,
            change=lambda current: _changed(current, write),
        )
        if updated is None:
            raise BillingAlertNotFound()
        _apply_destination_changes(home_team_id, alert_id, destination_changes)
    return _with_destination_types_of_team(home_team_id, updated)


def mute_alert(*, organization_id: UUID, alert_id: UUID, until: datetime | None) -> BillingAlert:
    home_team_id = _home_team_id(organization_id, alert_id)
    muted = platform_api.mute_organization_configuration(
        organization_id=organization_id, source_kind=SOURCE_KIND, configuration_id=alert_id, until=until
    )
    if muted is None:
        raise BillingAlertNotFound()
    return _with_destination_types_of_team(home_team_id, muted)


def delete_alert(*, organization_id: UUID, alert_id: UUID) -> None:
    """Deletes the alert with its destinations. Call it outside any transaction."""
    if not platform_api.delete_organization_configuration(
        organization_id=organization_id, source_kind=SOURCE_KIND, configuration_id=alert_id
    ):
        raise BillingAlertNotFound()


def alert_events(*, organization_id: UUID, alert_id: UUID, limit: int) -> PlatformAlertEvents:
    """The alert's checks that moved its state or failed, and the changes people made to it, in the
    last 30 days. Raises when ClickHouse fails."""
    return platform_api.alert_events(
        team_id=_home_team_id(organization_id, alert_id),
        configuration_id=alert_id,
        since=timezone.now() - EVENTS_LOOKBACK,
        limit=limit,
    )


def check_alert(*, organization_id: UUID, alert_id: UUID) -> BillingAlertCheck:
    """Reads the alert's billing total now and compares it with its threshold. Records nothing and sends nothing."""
    home_team_id = _home_team_id(organization_id, alert_id)
    try:
        return check_alert_now(home_team_id, _configuration(home_team_id, alert_id).source_config)
    except BillingAlertEvaluationError as error:
        raise BillingAlertCheckFailed(str(error)) from error
    except ValidationError as error:
        raise BillingAlertCheckFailed("This alert's settings are invalid. Edit and save it to check it.") from error


def list_destinations(*, organization_id: UUID, alert_id: UUID) -> tuple[BillingAlertDestination, ...]:
    stored = platform_api.list_alert_destinations(
        team_id=_home_team_id(organization_id, alert_id), configuration_id=alert_id
    )
    return tuple(_shown_destination(destination) for destination in stored)


def _shown_destination(destination: StoredAlertDestination) -> BillingAlertDestination:
    data = platform_api.redact_destination_data(destination.data)
    return BillingAlertDestination(
        id=destination.id,
        type=DestinationType(data["type"]),
        slack_channel_id=data.get("slack_channel_id") or None,
        slack_channel_name=data.get("slack_channel_name") or None,
        webhook_url=data.get("webhook_url") or None,
    )


def _home_team_id(organization_id: UUID, alert_id: UUID) -> int:
    team_id = platform_api.organization_home_team_ids(
        organization_id=organization_id, source_kind=SOURCE_KIND, configuration_ids=[alert_id]
    ).get(alert_id)
    if team_id is None:
        raise BillingAlertNotFound()
    return team_id


def _configuration(home_team_id: int, alert_id: UUID) -> PlatformAlertConfigurationView:
    # The home team came from an organization-scoped lookup, so a team-scoped read is safe here.
    configuration = platform_api.get_configuration(
        team_id=home_team_id, source_kinds=[SOURCE_KIND.value], configuration_id=alert_id
    )
    if configuration is None:
        raise BillingAlertNotFound()
    return configuration


def _with_destination_types_of_team(home_team_id: int, configuration: PlatformAlertConfigurationView) -> BillingAlert:
    types = platform_api.destination_types_by_configuration(team_id=home_team_id, configuration_ids=[configuration.id])
    return BillingAlert(
        configuration=configuration, home_team_id=home_team_id, destination_types=types.get(configuration.id, ())
    )


def _with_destination_types(
    organization_id: UUID, configurations: Collection[PlatformAlertConfigurationView]
) -> tuple[BillingAlert, ...]:
    team_ids = platform_api.organization_home_team_ids(
        organization_id=organization_id,
        source_kind=SOURCE_KIND,
        configuration_ids=[configuration.id for configuration in configurations],
    )
    configuration_ids_by_team: dict[int, list[UUID]] = defaultdict(list)
    for configuration_id, team_id in team_ids.items():
        configuration_ids_by_team[team_id].append(configuration_id)
    types: dict[UUID, tuple[str, ...]] = {}
    for team_id, configuration_ids in configuration_ids_by_team.items():
        types.update(
            platform_api.destination_types_by_configuration(team_id=team_id, configuration_ids=configuration_ids)
        )
    return tuple(
        BillingAlert(
            configuration=configuration,
            home_team_id=team_ids[configuration.id],
            destination_types=types.get(configuration.id, ()),
        )
        for configuration in configurations
        if configuration.id in team_ids
    )
