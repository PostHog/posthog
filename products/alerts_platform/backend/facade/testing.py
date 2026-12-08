"""Test doors for a source's own tests.

A source's tests set a configuration up and read back what a check decided. Both are rows this
product owns, so they cross as snapshots and ids rather than as model instances. A source's tests
also check its comparison correspondence here, because the platform cannot list its sources.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import fields
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from posthog.dataclasses import frozen

from products.alerts_platform.backend.delivery.evaluation import deliver_evaluation
from products.alerts_platform.backend.delivery.thread_store import LEGACY_EVENTS_PROVIDER
from products.alerts_platform.backend.facade.contracts import (
    AlertDeliveryRequest,
    DeliveryPath,
    HeldDeliveryAddress,
    PlatformAlertSnapshot,
    PlatformConfigurationSnapshot,
    SourceCorrespondence,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import (
    HoldRelease,
    HoldReleasedBy,
    OnMissingData,
    PlatformAlertOwner,
    PlatformAlertState,
)
from products.alerts_platform.backend.logic.platform_alert_events import PlatformAlertEventRow, insert_events
from products.alerts_platform.backend.logic.platform_reads import instance_view
from products.alerts_platform.backend.models import (
    PlatformAlert,
    PlatformAlertConfiguration,
    PlatformAlertDeliveryHold,
    PlatformAlertDeliveryPath,
    PlatformAlertThread,
)


def _configuration_snapshot(row: PlatformAlertConfiguration) -> PlatformConfigurationSnapshot:
    return PlatformConfigurationSnapshot(
        id=row.id,
        next_check_at=row.next_check_at,
        consecutive_failures=row.consecutive_failures,
        check_status=row.check_status,
        owner=row.owner,
    )


def create_configuration(**fields: Any) -> PlatformConfigurationSnapshot:
    """One configuration, as a source's test wants it. Team scoping is the caller's to hold."""
    configuration = PlatformAlertConfiguration.objects.create(**fields)
    return _configuration_snapshot(configuration)


def configuration(configuration_id: UUID) -> PlatformConfigurationSnapshot:
    """The configuration as it stands now, so a test can see a schedule the platform advanced.

    Raises rather than returning None: a test that re-reads a configuration it created is
    asserting about that row, so a missing one is a broken test rather than an outcome.
    """
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    return _configuration_snapshot(PlatformAlertConfiguration.objects.get(id=configuration_id))


def copy_of(legacy_configuration_id: UUID) -> PlatformConfigurationSnapshot:
    """The platform copy of a source's configuration, which a source's test made through its own code."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    return _configuration_snapshot(
        PlatformAlertConfiguration.objects.get(legacy_configuration_id=legacy_configuration_id)
    )


def hold_delivery(
    request: AlertDeliveryRequest,
    *,
    held_at: datetime,
    release_after: datetime,
    released: tuple[HoldRelease, HoldReleasedBy] | None = None,
) -> None:
    """Holds a request's delivery as a check would, or as one a release already decided."""
    PlatformAlertDeliveryHold.objects.for_team(request.team_id).create(
        team_id=request.team_id,
        configuration_id=request.configuration_id,
        evaluation_key=request.evaluation_key,
        reason="test",
        request=request.to_stored(),
        held_at=held_at,
        release_after=release_after,
        released_at=held_at if released else None,
        release_action=released[0] if released else None,
        released_by=released[1] if released else None,
    )


@frozen
class HoldSnapshot:
    release_action: str | None
    released_by: str | None
    release_after: datetime


def hold_release(address: HeldDeliveryAddress) -> HoldSnapshot:
    """A hold's release action, who released it, and its deadline."""
    hold = (
        PlatformAlertDeliveryHold.objects.for_team(address.team_id)
        .filter(configuration_id=address.configuration_id, evaluation_key=address.evaluation_key)
        .get()
    )
    return HoldSnapshot(
        release_action=hold.release_action, released_by=hold.released_by, release_after=hold.release_after
    )


def set_due_at(configuration_id: UUID, due_at: datetime) -> None:
    """Move a configuration's due time, so a test can run two checks against one schedule."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(next_check_at=due_at)


def release_held_delivery(
    *, team_id: int, configuration_id: UUID, evaluation_key: str, released_by: HoldReleasedBy, at: datetime
) -> None:
    """An evaluation whose delivery was held and then released with a send, as a message reader finds it."""
    PlatformAlertDeliveryHold.objects.for_team(team_id).create(
        team_id=team_id,
        configuration_id=configuration_id,
        evaluation_key=evaluation_key,
        reason="test",
        request={},
        held_at=at,
        release_after=at,
        released_at=at,
        release_action=HoldRelease.SEND,
        released_by=released_by,
    )


def deliver(request: AlertDeliveryRequest) -> int:
    """Send a recorded evaluation's delivery as the delivery activity does. Returns how many destinations took it."""
    return deliver_evaluation(request).sent


def count_still_due(configuration_ids: Iterable[UUID], *, at: datetime) -> int:
    """How many of these configurations a tick would still pick up at `at`."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    return PlatformAlertConfiguration.objects.filter(id__in=list(configuration_ids), next_check_at__lte=at).count()


def start_firing(
    configuration_id: UUID,
    *,
    team_id: int,
    at: datetime,
    delivered_via: DeliveryPath | None = None,
    sent_natively: bool = False,
    grouping_key: str = "",
    state: PlatformAlertState = PlatformAlertState.FIRING,
    notified_at: datetime | None = None,
) -> None:
    """Put a configuration's instance inside a firing, as live delivery can leave one. A `no_data`
    state is a firing group that lost its data, whose incident is still open.

    With `notified_at`, the firing was already announced then. Without it, the firing is still owed an
    announcement.

    With `delivered_via`, the firing's first delivery took that path, so its resolve takes it too.
    With `sent_natively`, a native transport sent the firing, as live delivery does for an alert
    its source owns.
    """
    PlatformAlert.objects.update_or_create(
        team_id=team_id,
        configuration_id=configuration_id,
        grouping_key=grouping_key,
        defaults={"state": state.value, "firing_started_at": at, "last_notified_at": notified_at},
    )
    if delivered_via is not None:
        PlatformAlertDeliveryPath.objects.for_team(team_id).create(
            team_id=team_id,
            configuration_id=str(configuration_id),
            grouping_key=grouping_key,
            episode_started_at=at,
            path=delivered_via.value,
        )
    if sent_natively:
        PlatformAlertThread.objects.for_team(team_id).create(
            team_id=team_id,
            configuration_id=configuration_id,
            grouping_key=grouping_key,
            provider="slack",
            channel_target="C0",
            episode_started_at=at,
        )


def record_legacy_emission(configuration_id: UUID, *, team_id: int, at: datetime) -> None:
    """Record that a delivery emitted the configuration's legacy events at `at`, as live delivery does."""
    thread = PlatformAlertThread.objects.for_team(team_id).create(
        team_id=team_id,
        configuration_id=configuration_id,
        provider=LEGACY_EVENTS_PROVIDER,
        channel_target="0",
        episode_started_at=datetime(1970, 1, 1, tzinfo=UTC),
    )
    # `updated_at` is `auto_now`, so a past time needs an update that skips it.
    PlatformAlertThread.objects.for_team(team_id).filter(id=thread.id).update(updated_at=at)


def set_check_status(configuration_id: UUID, check_status: str) -> None:
    """Mark a configuration's checks as failing or not, as checks outside the test can leave it."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(check_status=check_status)


def set_owner(configuration_id: UUID, owner: PlatformAlertOwner) -> None:
    """Hand a configuration to an owner without touching its source's row, as a handback that lands
    after a request read the row leaves it. The caller holds the team scope."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(owner=owner)


def set_check_interval_minutes(configuration_id: UUID, minutes: int) -> None:
    """Set a configuration's cadence, as an edit to its source's row leaves it. The caller holds the team scope."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(check_interval_minutes=minutes)


def set_evaluation_window(configuration_id: UUID, *, periods: int, datapoints: int) -> None:
    """Set how many of the last checks must breach. The caller holds the team scope."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(
        evaluation_periods=periods, datapoints_to_alarm=datapoints
    )


def set_on_missing_data(configuration_id: UUID, on_missing_data: OnMissingData) -> None:
    """Set what a missing group means, without the source's validation. The caller holds the team scope."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(on_missing_data=on_missing_data.value)


def set_source_config(configuration_id: UUID, source_config: dict[str, Any]) -> None:
    """Store a configuration's `source_config` as it is, without validation, as a copy made under an
    older schema keeps it. The caller holds the team scope."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(source_config=source_config)


def set_snooze_until(configuration_id: UUID, snooze_until: datetime | None) -> None:
    """Set a configuration's mute as it is, with no schedule change, as an expired snooze leaves it. The
    caller holds the team scope."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(snooze_until=snooze_until)


def mute_group(configuration_id: UUID, *, team_id: int, grouping_key: str, until: datetime) -> None:
    """Mute one group of a configuration on its own, leaving the configuration and its other groups unmuted."""
    PlatformAlert.objects.update_or_create(
        team_id=team_id,
        configuration_id=configuration_id,
        grouping_key=grouping_key,
        defaults={"snooze_until": until},
    )


def forget_source_row(configuration_id: UUID) -> None:
    """Turn a copy into an alert its source keeps no row for, as a native create leaves it. The caller
    holds the team scope."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(legacy_configuration_id=None)


def set_created_by(configuration_id: UUID, created_by_id: int | None) -> None:
    """Store a configuration's creator, as a backfill of a copy's creator leaves it. The caller holds the
    team scope."""
    # nosemgrep: idor-lookup-without-team — fail-closed model; the caller holds the team scope
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(created_by_id=created_by_id)


def set_enabled(configuration_id: UUID, enabled: bool) -> None:
    """Switch a configuration on or off, as a broken check the platform owns leaves it.

    A test door with no production caller. The caller holds the team scope.
    """
    # nosemgrep: idor-lookup-without-team, platform-alert-state-direct-mutation — test door, see the docstring
    PlatformAlertConfiguration.objects.filter(id=configuration_id).update(enabled=enabled)


def record_check(
    configuration_id: UUID,
    *,
    team_id: int,
    at: datetime,
    previous_state: str,
    state: str,
    error_message: str | None = None,
    value: float | None = None,
    condition: dict[str, Any] | None = None,
    query_duration_ms: int | None = None,
    source_detail: dict[str, Any] | None = None,
) -> None:
    """Write one ungrouped check to the platform's ClickHouse history, as a check that ran at `at`."""
    insert_events(
        team_id,
        [
            PlatformAlertEventRow(
                team_id=team_id,
                source_kind=SourceKind.LOGS.value,
                configuration_id=configuration_id,
                alert_id=configuration_id,
                grouping_key="",
                evaluation_key=f"slot:{at.isoformat()}",
                kind="check",
                alert_name="",
                previous_state=previous_state,
                state=state,
                episode_started_at=None,
                value=value,
                labels={},
                condition_snapshot=condition or {},
                source_config_snapshot={},
                query_duration_ms=query_duration_ms,
                error_message=error_message,
                consecutive_failures=0,
                muted_notification="",
                occurred_at=at,
                source_detail=source_detail or {},
            )
        ],
    )


def released_hold(
    configuration_id: UUID,
    *,
    team_id: int,
    at: datetime,
    action: HoldRelease,
    released_by: HoldReleasedBy,
) -> None:
    """Write a hold on the check `record_check` wrote at `at`, already released."""
    PlatformAlertDeliveryHold.objects.for_team(team_id).create(
        team_id=team_id,
        configuration_id=configuration_id,
        evaluation_key=f"slot:{at.isoformat()}",
        reason="test",
        request={},
        held_at=at,
        release_after=at,
        released_at=at,
        release_action=action,
        released_by=released_by,
    )


def alert_for(configuration_id: UUID, *, grouping_key: str = "") -> PlatformAlertSnapshot | None:
    """The instance row a check wrote, or None when no check has written one."""
    row = (
        PlatformAlert.objects.select_related("configuration")
        .filter(configuration_id=configuration_id, grouping_key=grouping_key)
        .first()
    )
    return None if row is None else instance_view(row, row.configuration)


def undeclared_policy_divergences(correspondence: SourceCorrespondence) -> frozenset[str]:
    """The `AlertPolicy` flags on which a source's two stacks differ and it declares no divergence.

    A source's own tests assert this is empty.
    """
    production, platform = correspondence.production_policy, correspondence.platform_policy
    configured = {f.name for f in fields(production) if getattr(production, f.name) != getattr(platform, f.name)}
    # Coverage rather than equality: a source may also declare a deliberate difference no flag
    # describes, and must not be forced to invent one to hang the declaration on.
    return frozenset(configured - {divergence.policy_flag for divergence in correspondence.intentional_divergences})
