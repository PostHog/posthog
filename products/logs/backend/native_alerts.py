"""Logs alerts the logs API reads from and writes to the alerts platform: those with no logs row, which
only the platform keeps, and the copies the platform owns, whose settings it keeps. A copy whose logs row
was deleted is one of the first kind, under its logs row's id. An edit of either kind writes the platform
alone.

Each function takes ids and returns the platform's view, so the logs API presents the alert with
`LogsAlertConfiguration.from_platform_view` and never holds a row it could save.
"""

from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from django.utils import timezone

from products.alerts_platform.backend.facade.api import (
    create_configuration,
    delete_configuration,
    get_configuration,
    list_configurations,
    native_configuration_keys,
    owned_copies,
    owned_copy_keys,
    update_configuration,
)
from products.alerts_platform.backend.facade.contracts import (
    Grouping,
    OwnedCopyKey,
    PlatformAlertConfigurationView,
    SourceKind,
)
from products.logs.backend.models import LogsAlertConfiguration
from products.logs.backend.platform_ownership import platform_change_of, platform_edit_of

_LOGS: Final = (SourceKind.LOGS.value,)


def native_alert_view(*, team_id: int, alert_id: UUID, lock: bool = False) -> PlatformAlertConfigurationView | None:
    """The team's logs alert with no logs row whose public id is `alert_id`, or None: one created without
    a logs row, or a copy the platform owns whose logs row is gone. With `lock`, call it inside a
    transaction."""
    return _platform_view(team_id=team_id, alert_id=alert_id, lock=lock, rowless_only=True)


def locked_alert_view(*, team_id: int, alert_id: UUID) -> PlatformAlertConfigurationView | None:
    """The configuration the platform keeps for the alert, with or without a logs row, locked. Call it inside a
    transaction."""
    return _platform_view(team_id=team_id, alert_id=alert_id, lock=True, rowless_only=False)


def _platform_view(
    *, team_id: int, alert_id: UUID, lock: bool, rowless_only: bool
) -> PlatformAlertConfigurationView | None:
    view = get_configuration(team_id=team_id, source_kinds=_LOGS, configuration_id=alert_id, lock=lock)
    if view is not None and view.legacy_configuration_id is None:
        return view
    copy = owned_copies(team_id=team_id, source_kind=SourceKind.LOGS, legacy_configuration_ids=[alert_id]).get(alert_id)
    if copy is None:
        return None
    # A logs row on any team, such as the environment of the copy's project, still serves the alert itself.
    if rowless_only and LogsAlertConfiguration.objects.filter(id=alert_id).exists():
        return None
    return get_configuration(team_id=team_id, source_kinds=_LOGS, configuration_id=copy.id, lock=lock)


def native_alert_keys(team_id: int, *, created_by_uuid: UUID | None = None) -> tuple[tuple[datetime, UUID], ...]:
    """`(created_at, id)` of each of the team's logs alerts with no logs row, for paging them beside logs rows."""
    return native_configuration_keys(team_id=team_id, source_kind=SourceKind.LOGS, created_by_uuid=created_by_uuid)


def native_alert_views(team_id: int, alert_ids: Collection[UUID]) -> tuple[PlatformAlertConfigurationView, ...]:
    """The named logs alerts created without a logs row, in no particular order."""
    if not alert_ids:
        return ()
    page = list_configurations(
        team_id=team_id, source_kinds=_LOGS, limit=len(alert_ids), offset=0, configuration_ids=alert_ids
    )
    return tuple(view for view in page.configurations if view.legacy_configuration_id is None)


def owned_copy_alert_keys(team_id: int) -> tuple[OwnedCopyKey, ...]:
    """The team's logs alerts that keep a logs row and that the platform owns, newest first."""
    return owned_copy_keys(team_id=team_id, source_kind=SourceKind.LOGS)


def owned_copy_views(team_id: int, alert_ids: Collection[UUID]) -> dict[UUID, PlatformAlertConfigurationView]:
    """The platform's view of each named logs alert it owns that keeps a logs row, keyed by the alert's id."""
    return owned_copies(team_id=team_id, source_kind=SourceKind.LOGS, legacy_configuration_ids=alert_ids)


def create_native(
    *,
    team_id: int,
    fields: Mapping[str, Any],
    grouping: Grouping | None,
    labels: dict[str, str] | None,
    annotations: dict[str, str] | None,
    send_resolved: bool | None,
    created_by_id: int,
) -> PlatformAlertConfigurationView:
    """Creates a logs alert on the platform alone, from the logs API's settings with their defaults applied.

    Raises `PlatformAlertCreateRefused` at the team's cap, and `InvalidPlatformAlertEdit` for settings the
    platform's logs schema rejects.
    """
    edit = platform_edit_of(
        LogsAlertConfiguration(team_id=team_id, **fields),
        grouping if grouping is not None else Grouping(),
        labels,
        annotations,
        send_resolved,
    )
    return create_configuration(
        team_id=team_id, source_kind=SourceKind.LOGS, edit=edit, created_by_id=created_by_id, natively=True
    )


def update_native(
    *,
    team_id: int,
    alert_id: UUID,
    changes: Mapping[str, Any],
    grouping: Grouping | None,
    labels: dict[str, str] | None,
    annotations: dict[str, str] | None,
    send_resolved: bool | None,
    snooze_until: datetime | None,
    snooze_changed: bool,
    authorize_locked: Callable[[Mapping[str, Any]], None] | None = None,
) -> PlatformAlertConfigurationView | None:
    """Writes a logs API edit onto the configuration the platform owns, and leaves any logs row as it was.
    `changes` holds the logs API's fields, only the ones the edit names. None when the alert is gone.
    `authorize_locked` sees the stored values of the edited fields, its filters, its snooze, its state and whether it is enabled, read
    under the lock before the edit applies.

    Raises `InvalidPlatformAlertEdit` for an edit the platform's logs schema rejects.
    """
    view = _platform_view(team_id=team_id, alert_id=alert_id, lock=True, rowless_only=False)
    if view is None:
        return None
    alert = LogsAlertConfiguration.from_platform_view(view, team_id=team_id, now=timezone.now())
    if authorize_locked is not None:
        authorize_locked(
            {name: getattr(alert, name) for name in changes}
            | {
                "enabled": alert.enabled,
                "filters": alert.filters,
                "snooze_until": alert.snooze_until,
                "state": alert.state,
            }
        )
    for field, value in changes.items():
        setattr(alert, field, value)
    return update_configuration(
        team_id=team_id,
        source_kinds=_LOGS,
        configuration_id=view.id,
        change=platform_change_of(alert, grouping, labels, annotations, send_resolved),
        snooze_until=snooze_until,
        snooze_changed=snooze_changed,
    )


def delete_native(*, team_id: int, alert_id: UUID) -> bool:
    """Deletes the configuration, closing its firing and removing its destinations. False when it was
    already gone."""
    view = native_alert_view(team_id=team_id, alert_id=alert_id)
    if view is None:
        return False
    return delete_configuration(team_id=team_id, source_kinds=_LOGS, configuration_id=view.id)
