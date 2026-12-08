"""The shared alert tables, as a source adapter and this product's own API see them.

A source reads a batch of checks, reports what it decided, and can copy its own configurations
in. A reader asks for configurations and gets contracts. Neither ever holds one of these rows,
so every write and every scheduling rule has one home.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from products.alerts_platform.backend.facade.contracts import (
    AlertDeliveryRequest,
    AlertDestinationData,
    AlertDestinationGroup,
    AlertEventKind,
    AlertReceiverEdit,
    AlertRouteEdit,
    ControlChangeKind,
    DeletedSourceDestinations,
    DestinationSend,
    DestinationType,
    EnabledNativeConfiguration,
    HeldAlertSearchMatch,
    HeldDeliveryAddress,
    LegacyAlertHistory,
    LegacyHistoryCopyRun,
    LegacyRowSwitchOffRun,
    NativeConfigurationMatch,
    NewAlertDestination,
    OrganizationAlertSettings,
    OwnedCopyKey,
    PlatformAlertCheckInput,
    PlatformAlertConfigurationEdit,
    PlatformAlertConfigurationPage,
    PlatformAlertConfigurationView,
    PlatformAlertEvents,
    PlatformAlertFacets,
    PlatformAlertHistory,
    PlatformAlertListHistory,
    PlatformAlertOutcome,
    PlatformAlertReader,
    PlatformAlertRuntime,
    PlatformAlertSnapshot,
    PlatformAlertUpsert,
    PlatformCheckEntry,
    PlatformCheckEventPage,
    PlatformCheckPage,
    PlatformControlChangePage,
    PlatformControlHistory,
    PlatformLastCheck,
    PlatformOwnershipHandover,
    SourceDestination,
    SourceKind,
    StateInterval,
    StoredAlertDestination,
    StoredAlertReceiver,
    StoredAlertRoute,
    VerdictChange,
)
from products.alerts_platform.backend.facade.enums import (
    HoldRelease,
    HoldReleasedBy,
    PlatformAlertOwner,
    PlatformAlertState,
)
from products.alerts_platform.backend.logic import (
    alert_destinations,
    alert_routes,
    alert_routing,
    delivery_holds,
    destination_handoff,
    destination_sends,
    legacy_history_copy,
    legacy_row_switch_off,
    managed_clients,
    organization_alerts,
    platform_alert_events,
    platform_lifecycle,
    platform_reads,
    platform_writes,
    state_timeline as state_timeline_logic,
    verdict_changes,
)


def due_checks(
    team_id: int,
    source_kind: str,
    slot: str,
    cutoff: datetime,
    *,
    configuration_ids: Collection[str] | None = None,
    chunk: int = 0,
    chunks: int = 1,
) -> tuple[PlatformAlertCheckInput, ...]:
    """Every check one batch key owes, flattened as a source reads them, or only the named ones."""
    return platform_lifecycle.due_checks(
        team_id, source_kind, slot, cutoff, configuration_ids=configuration_ids, chunk=chunk, chunks=chunks
    )


def due_check_ids(
    team_id: int, source_kind: str, slot: str, cutoff: datetime, *, exclude: Collection[str] = (), limit: int
) -> tuple[str, ...]:
    """The first `limit` due ids of one batch key, skipping `exclude`, without their runtime state."""
    return platform_lifecycle.due_check_ids(team_id, source_kind, slot, cutoff, exclude=exclude, limit=limit)


def record_outcomes(team_id: int, outcomes: Sequence[PlatformAlertOutcome], now: datetime) -> int:
    """The platform's only write of state and schedule. Returns how many rows it wrote."""
    return platform_lifecycle.record_outcomes(team_id, outcomes, now)


def release_hold(
    address: HeldDeliveryAddress, *, action: HoldRelease, released_by: HoldReleasedBy, now: datetime
) -> AlertDeliveryRequest | None:
    """Releases a held delivery. Returns the request when the caller should start its delivery,
    which it does with `start_deliveries` so the delivery keeps its usual id."""
    return delivery_holds.release_hold(address, action=action, released_by=released_by, now=now)


def record_hold_delivery_started(address: HeldDeliveryAddress, *, now: datetime) -> None:
    """Marks a released send's delivery as started. Call it after `start_deliveries` returns, or the
    safety net starts the delivery again once a grace period passes, and the delivery's id dedups it."""
    delivery_holds.record_delivery_started([address], now)


def reschedule_hold(address: HeldDeliveryAddress, *, release_after: datetime) -> bool:
    """Moves an unreleased hold's safety-net deadline. Returns False when nothing was held."""
    return delivery_holds.reschedule_hold(address, release_after=release_after)


def source_suppressed_holds_by_public_id(
    *, team_id: int, public_id: UUID, evaluation_keys: Collection[str]
) -> frozenset[str]:
    """The named evaluations of an alert the platform owns whose held delivery its source released
    with a suppress. A suppress by the safety net, for a configuration turned off, is left out."""
    return delivery_holds.source_suppressed_holds_by_public_id(team_id, public_id, evaluation_keys)


def record_verdict_change(change: VerdictChange, *, now: datetime) -> AlertDeliveryRequest | None:
    """Records one follow-up about a firing that already went out, and returns the delivery to start
    with `start_deliveries`, or None when there is nothing to send.

    Writes only the follow-up's history row, so it leaves state, schedule and holds alone. A second
    call for the same firing starts the same delivery, whose id and threads send it once. Raises
    `VerdictChangeNotRecorded` when the row could not be written, which a retry can recover.
    """
    return verdict_changes.record_verdict_change(change, now=now)


def delivery_held_back(address: HeldDeliveryAddress) -> bool:
    """Whether an evaluation's delivery is held and not released with a send, so it has not gone out."""
    return delivery_holds.blocks_delivery(address.team_id, address.configuration_id, address.evaluation_key)


def record_verdict_changed(
    address: HeldDeliveryAddress, *, episode_started_at: datetime | None, now: datetime
) -> AlertDeliveryRequest | None:
    """Announces that a source's later verdict contradicts the one a delivered firing carried, in
    that firing's thread. Returns the request the caller starts, or None when nothing is to be sent.

    Records nothing and returns None until the source can word a follow-up, which
    `record_verdict_change` then records and delivers.
    """
    return None


def hold_released_by(address: HeldDeliveryAddress) -> HoldReleasedBy | None:
    """Who released an evaluation's held delivery, so a source can word the message that the release sent.
    None when the evaluation was never held or is still held."""
    return delivery_holds.hold_released_by(address)


def slot_of(next_check_at: datetime | None, cutoff: datetime) -> str:
    """The minute a configuration is due for."""
    return platform_lifecycle.slot_of(next_check_at, cutoff)


def upsert_configuration(upsert: PlatformAlertUpsert, *, revive: bool = False) -> bool:
    """Copy one of a source's own configurations in. True when it created the row."""
    return platform_lifecycle.upsert_configuration(upsert, revive=revive)


def upsert_if_running(upsert: PlatformAlertUpsert, *, revive: bool = False) -> None:
    """Copy one configuration in only when its team already runs that source here.

    `revive` says the source alert was just created or turned back on, so the copy starts clean.
    """
    platform_lifecycle.upsert_if_running(upsert, revive=revive)


def refresh_settings(team_id: int, configuration_id: UUID, upsert: PlatformAlertUpsert) -> None:
    """Write a source's current settings onto its copy, leaving the schedule and state alone."""
    platform_lifecycle.refresh_settings(team_id, configuration_id, upsert)


def take_ownership(handover: PlatformOwnershipHandover) -> bool:
    """Makes the platform the owner of a copied alert, carrying on from the source's state."""
    return platform_lifecycle.take_ownership(handover)


def reset_broken(*, team_id: int, public_id: UUID, at: datetime) -> int | None:
    """Clears a broken alert the platform owns. Returns the failure count it cleared, or None when not broken."""
    return platform_lifecycle.reset_broken(team_id=team_id, public_id=public_id, at=at)


def disable_configurations(
    source_kind: SourceKind, *, team_id: int | None = None, legacy_configuration_ids: Collection[UUID] | None = None
) -> int:
    """Switch off a source's copies, or one team's, or the copies of named source alerts. Returns how many it switched off."""
    return platform_lifecycle.disable_configurations(
        source_kind.value, team_id=team_id, legacy_configuration_ids=legacy_configuration_ids
    )


def list_configurations(
    *,
    team_id: int,
    source_kinds: Sequence[str],
    limit: int,
    offset: int,
    legacy_configuration_id: UUID | None = None,
    configuration_ids: Collection[UUID] | None = None,
    created_by_uuid: UUID | None = None,
    held_only: bool = False,
    reader: PlatformAlertReader | None = None,
) -> PlatformAlertConfigurationPage:
    """One page of configurations a caller may read, with the total behind it. With a
    `legacy_configuration_id`, only the copy of that source row. With `configuration_ids`, only those.
    With `created_by_uuid`, only the ones that user created. With `held_only`, only the ones whose
    settings the platform holds: those with no source row, and the copies it owns. With a `reader`,
    only the ones whose watched object the reader may view, for a kind with `object_access`, and only
    the held ones, for a `read_only` kind."""
    return platform_reads.list_configurations(
        team_id=team_id,
        source_kinds=source_kinds,
        limit=limit,
        offset=offset,
        legacy_configuration_id=legacy_configuration_id,
        configuration_ids=configuration_ids,
        created_by_uuid=created_by_uuid,
        held_only=held_only,
        reader=reader,
    )


def configuration_facets(
    *, team_id: int, source_kinds: Sequence[str], reader: PlatformAlertReader | None = None
) -> PlatformAlertFacets:
    """How many of the configurations a caller may read match each value the list filters on."""
    return platform_reads.configuration_facets(team_id=team_id, source_kinds=source_kinds, reader=reader)


def owned_copies_by_legacy_id(
    *, team_id: int, source_kind: SourceKind, legacy_configuration_ids: Collection[UUID]
) -> dict[UUID, PlatformAlertConfigurationView]:
    """The copies of the named source rows that the platform owns, by source row id, so a source can
    show their settings as the platform holds them. The views carry no instances. A row with no such
    copy is left out."""
    return platform_reads.owned_copies_by_legacy_id(
        team_id=team_id, source_kind=source_kind.value, legacy_configuration_ids=legacy_configuration_ids
    )


def native_configuration_keys(
    *, team_id: int, source_kind: SourceKind, created_by_uuid: UUID | None = None
) -> tuple[tuple[datetime, UUID], ...]:
    """`(created_at, id)` of every alert of a kind with no source row, newest first. A source that keeps
    rows for its other alerts pages the two together on these, then reads only the page with
    `list_configurations`. With `created_by_uuid`, only the ones that user created."""
    return platform_reads.native_configuration_keys(
        team_id=team_id, source_kind=source_kind.value, created_by_uuid=created_by_uuid
    )


def owned_copy_keys(*, team_id: int, source_kind: SourceKind) -> tuple[OwnedCopyKey, ...]:
    """Every copy of a kind the platform owns, newest first, for a source that lists those alerts
    from the platform. A copy carries its source row's `created_at` and creator. A caller that needs
    a subset filters this one read, so a handover between two reads cannot drop an alert."""
    return platform_reads.owned_copy_keys(team_id=team_id, source_kind=source_kind.value)


def owned_copies(
    *, team_id: int, source_kind: SourceKind, legacy_configuration_ids: Collection[UUID]
) -> dict[UUID, PlatformAlertConfigurationView]:
    """The copies the platform owns of these source rows, keyed by source row id, for a source that
    shows such an alert's settings from its copy. Each view carries no instances."""
    return platform_reads.owned_copies(
        team_id=team_id, source_kind=source_kind.value, legacy_configuration_ids=legacy_configuration_ids
    )


def rows_with_counted_copies(
    *,
    team_id: int,
    source_kind: SourceKind,
    legacy_configuration_ids: Collection[UUID],
    enabled_only: bool = False,
    check_interval_minutes: int | None = None,
) -> frozenset[UUID]:
    """Which of these source rows have a copy the platform owns that `count_configurations(held_only=True)`
    with the same filters counts. A source that adds its own rows to that count drops these rows, so an
    alert whose row says the source owns it and whose copy says the platform does counts once. Such a
    row still counts when its copy does not match the filters."""
    return platform_reads.rows_with_counted_copies(
        team_id=team_id,
        source_kind=source_kind.value,
        legacy_configuration_ids=legacy_configuration_ids,
        enabled_only=enabled_only,
        check_interval_minutes=check_interval_minutes,
    )


def native_configuration_matches(
    *,
    team_id: int,
    source_kind: SourceKind,
    search: str | None = None,
    owned_copies: bool = False,
    source_config_contains: Mapping[str, Any] | None = None,
    created_by_id: int | None = None,
) -> tuple[NativeConfigurationMatch, ...]:
    """Every alert of a kind with no source row, with what a source's list filters, sorts and pages
    them on beside its own rows. With `owned_copies`, also the copies the platform owns, so a source
    lists such an alert from its copy's settings. With `search`, only the ones whose name matches it,
    exact and similar alike: the source keeps only the exact tier when any row of either kind is exact.
    With `source_config_contains` or `created_by_id`, only the ones whose `source_config` holds that
    object or that user created, filtered in the database before anything is read."""
    return platform_reads.native_configuration_matches(
        team_id=team_id,
        source_kind=source_kind.value,
        search=search,
        owned_copies=owned_copies,
        source_config_contains=source_config_contains,
        created_by_id=created_by_id,
    )


def search_held_configurations(
    *, team_ids: Collection[int], source_kind: SourceKind, query: str | None
) -> tuple[HeldAlertSearchMatch, ...]:
    """The alerts of a kind whose settings the platform holds in these teams, for a source's search
    beside its own rows: every alert with no source row, and every copy the platform owns. Ranked by
    how well the name matches `query` on core search's scale, or in name order without one. Every
    match comes back, so the source can apply its own read gates before it pages. Runtime state stays
    out: read it for the page with `runtime_by_public_id`."""
    return platform_reads.search_held_configurations(team_ids=team_ids, source_kind=source_kind.value, query=query)


def check_kinds() -> tuple[str, ...]:
    """The history `kind` values that are checks. Follow-ups and control-plane changes share the history
    table, and a kind added later stays out of the checks until a reader opts in."""
    return platform_alert_events.CHECK_KINDS


def held_configuration_ids(*, team_id: int, source_kind: SourceKind) -> list[UUID]:
    """The ids of a team's alerts of a kind whose settings the platform holds: every alert with no source row,
    and every copy the platform owns."""
    return platform_reads.held_configuration_ids(team_id=team_id, source_kind=source_kind.value)


def enabled_native_configurations(
    *,
    team_ids: Collection[int],
    source_kind: SourceKind,
    created_by_id: int | None = None,
    source_config_key: str | None = None,
    values: Collection[Any] = (),
    limit: int | None = None,
    firing_at: datetime | None = None,
    errored_at: datetime | None = None,
    owned_copies: bool = False,
    subscribed_by_id: int | None = None,
) -> tuple[EnabledNativeConfiguration, ...]:
    """The enabled alerts of a kind with no source row in these teams, and with `owned_copies` also the
    copies the platform owns, newest first. With
    `created_by_id`, only the ones that user created. With `subscribed_by_id`, only the ones whose
    subscriber destinations name that user. With `source_config_key`, only the ones whose
    `source_config[key]` is one of `values`. With `limit`, at most that many. With `firing_at`, only
    the ones a reader sees firing then: a group fires, the last check succeeded, and no mute holds. With
    `errored_at`, only the ones a reader sees errored then: the last check failed, and no mute holds."""
    return platform_reads.enabled_native_configurations(
        team_ids=team_ids,
        source_kind=source_kind.value,
        created_by_id=created_by_id,
        source_config_key=source_config_key,
        values=values,
        limit=limit,
        firing_at=firing_at,
        errored_at=errored_at,
        owned_copies=owned_copies,
        subscribed_by_id=subscribed_by_id,
    )


def source_config_values(
    *, team_ids: Collection[int], source_kind: SourceKind, source_config_key: str, values: Collection[Any]
) -> set[Any]:
    """Which of `values` an alert of a kind in these teams holds as `source_config[key]`, enabled or
    not, whether or not its source keeps a row for it."""
    return platform_reads.source_config_values(
        team_ids=team_ids, source_kind=source_kind.value, source_config_key=source_config_key, values=values
    )


def native_configuration_ids_by_source_config(
    *,
    team_id: int,
    source_kind: SourceKind,
    source_config_key: str,
    values: Collection[Any],
    owned_copies_except: Collection[UUID] | None = None,
) -> dict[Any, list[UUID]]:
    """The ids of a kind's alerts with no source row in the team, oldest first, by which of `values` each
    holds as `source_config[key]`, enabled or not. With `owned_copies_except`, also the copies the platform
    owns, apart from those of the source rows it names. A value no alert holds is left out."""
    return platform_reads.native_configuration_ids_by_source_config(
        team_id=team_id,
        source_kind=source_kind.value,
        source_config_key=source_config_key,
        values=values,
        owned_copies_except=owned_copies_except,
    )


def configuration_team_id(*, public_id: UUID, source_kind: SourceKind) -> int | None:
    """The team of the alert of a kind whose public id is `public_id`, with a source row or without, or
    None when the platform has none. The caller authorizes against the team before it acts on the alert."""
    return platform_reads.configuration_team_id(public_id=public_id, source_kind=source_kind.value)


def owned_configuration_ids_without_source_rows(
    *,
    team_id: int,
    source_kind: SourceKind,
    source_config_key: str,
    values: Collection[Any],
    existing_source_ids: Callable[[Collection[UUID]], Collection[UUID]],
) -> tuple[UUID, ...]:
    """Ids of the team's alerts of a kind the platform owns whose `source_config[key]` is one of
    `values` and that have no source row, such as the alerts left on a set of deleted insights.
    `existing_source_ids` returns which of the given source row ids still exist."""
    return platform_reads.owned_configuration_ids_without_source_rows(
        team_id=team_id,
        source_kind=source_kind.value,
        source_config_key=source_config_key,
        values=values,
        existing_source_ids=existing_source_ids,
    )


def count_configurations(
    *,
    team_id: int,
    source_kind: SourceKind,
    enabled_only: bool = False,
    check_interval_minutes: int | None = None,
    exclude_id: UUID | None = None,
    source_config_contains: Mapping[str, Any] | None = None,
    held_only: bool = False,
) -> int:
    """How many alerts of a kind a team has on the platform. For a source's admission. With
    `exclude_id`, the alert an edit is checked for is left out. With `held_only`, only the ones whose
    settings the platform holds: those with no source row, and the copies it owns.

    A source that keeps rows counts the rows it owns and adds `held_only`. That counts a moved alert
    once, from its copy, also after its row is deleted. A copy its row owns stands for that row, and a
    copy left by a delete from before copies went with their row counts nothing.
    """
    return platform_reads.count_configurations(
        team_id=team_id,
        source_kind=source_kind.value,
        enabled_only=enabled_only,
        check_interval_minutes=check_interval_minutes,
        exclude_id=exclude_id,
        source_config_contains=source_config_contains,
        held_only=held_only,
    )


def hold_cap_lock(*, team_id: int, source_kind: SourceKind) -> None:
    """The lock the platform holds while a source checks its caps, for a source creating an alert
    outside the platform. Call it inside the create's transaction."""
    platform_writes.hold_cap_lock(team_id, source_kind)


def held_configuration(
    *, team_id: int, source_kinds: Sequence[str], public_id: UUID, lock: bool = False
) -> PlatformAlertConfigurationView | None:
    """The alert whose settings the platform holds under the public id `public_id`: one whose source keeps
    no row, or a copy the platform owns. None otherwise, or when the caller may not read its kind. With
    `lock`, call it inside a transaction: the row stays locked until it ends."""
    return platform_reads.held_configuration(team_id=team_id, source_kinds=source_kinds, public_id=public_id, lock=lock)


def get_configuration(
    *,
    team_id: int,
    source_kinds: Sequence[str],
    configuration_id: UUID,
    lock: bool = False,
    reader: PlatformAlertReader | None = None,
) -> PlatformAlertConfigurationView | None:
    """One configuration, or None when it does not exist or the caller may not read it. With a
    `reader`, None also when the reader may not view its watched object, for a kind with `object_access`,
    or when the platform does not hold it, for a `read_only` kind.

    With `lock`, call it inside a transaction: the row stays locked until it ends, so a delete waits.
    """
    return platform_reads.get_configuration(
        team_id=team_id, source_kinds=source_kinds, configuration_id=configuration_id, lock=lock, reader=reader
    )


def runtime_by_public_id(*, team_id: int, public_ids: Collection[UUID]) -> dict[UUID, PlatformAlertRuntime]:
    """The runtime state of each named alert the platform owns, keyed by its public id."""
    return platform_reads.runtime_by_public_id(team_id=team_id, public_ids=public_ids)


def record_managed_request(
    *,
    team_id: int,
    action: str | None,
    status_code: int,
    alert_id: str | None,
    event_source: str,
    method: str | None,
    managed_read_header: str | None,
    token_can_write: bool,
) -> None:
    """Stamps the alert that a successful single-alert request from a declarative client, such as
    Terraform, read or changed. A source alert viewset calls it for every response it finalizes.

    `alert_id` is the `id` of the response body, which is the alert's public id. `event_source` is
    `posthog.event_usage.get_event_source` of the request, and `managed_read_header` is the value of
    its `MANAGED_READ_HEADER`. `token_can_write` says whether the request's API token holds the
    write scope of the alert's API. A failed stamp is captured and never fails the request.
    """
    managed_clients.record_managed_request(
        team_id=team_id,
        action=action,
        status_code=status_code,
        alert_id=alert_id,
        event_source=event_source,
        method=method,
        managed_read_header=managed_read_header,
        token_can_write=token_can_write,
    )


def legacy_events_emitted_since(*, team_id: int, public_id: UUID, since: datetime) -> bool:
    """Whether a delivery claimed or emitted the alert's legacy events, the events its HogFunctions
    hear, at or after `since`. An emitted event waits in a queue for the HogFunctions, so a caller
    that retires them waits until the alert has been quiet for longer than that queue takes."""
    return platform_reads.legacy_events_emitted_since(team_id=team_id, public_id=public_id, since=since)


def firing_delivers_through_hog_functions(*, team_id: int, public_id: UUID) -> bool:
    """Whether a firing the alert is in now stored the HogFunction path when it started. Each firing
    keeps the path it started on, so a caller that moves the alert's HogFunctions mid-firing reads
    this as well as the path a new firing would take."""
    return platform_reads.firing_delivers_through_hog_functions(team_id=team_id, public_id=public_id)


def check_page_by_public_id(
    *, team_id: int, public_id: UUID, since: datetime, until: datetime, limit: int, offset: int
) -> PlatformCheckPage | None:
    """A page of one owned alert's checks in a window, newest first, or None when the platform does not own it.

    Raises when ClickHouse fails, so a caller can fall back to what it shows without the platform.
    """
    return platform_reads.check_page_by_public_id(
        team_id=team_id,
        public_id=public_id,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )


def checks_with_detail_by_public_id(
    *,
    team_id: int,
    public_ids: Collection[UUID],
    detail_paths: Sequence[Sequence[str]],
    since: datetime,
    limit: int,
) -> dict[UUID, tuple[PlatformCheckEntry, ...]]:
    """Each named owned alert's newest `limit` checks since `since` whose source detail holds
    every one of `detail_paths`, newest first, keyed by its public id.

    Raises when ClickHouse fails, so a caller can fall back to what it shows without the platform.
    """
    return platform_reads.checks_with_detail_by_public_id(
        team_id=team_id,
        public_ids=public_ids,
        detail_paths=detail_paths,
        since=since,
        limit=limit,
    )


def history_by_public_id(
    *, team_id: int, public_ids: Collection[UUID], since: datetime, until: datetime
) -> dict[UUID, PlatformAlertHistory]:
    """The check history in a window of each named alert the platform owns, keyed by its public id.

    Raises when ClickHouse fails, so a caller can fall back to what it shows without the platform.
    """
    return platform_reads.history_by_public_id(team_id=team_id, public_ids=public_ids, since=since, until=until)


def last_check_by_public_id(*, team_id: int, public_ids: Collection[UUID]) -> dict[UUID, PlatformLastCheck]:
    """The newest check of each named alert the platform owns, keyed by its public id.

    Raises when ClickHouse fails, so a caller can fall back to what it shows without the platform.
    """
    return platform_reads.last_check_by_public_id(team_id=team_id, public_ids=public_ids)


def notable_checks_by_public_id(
    *, team_id: int, public_id: UUID, since: datetime, limit: int, copies_before: bool = False
) -> PlatformCheckEventPage | None:
    """The newest `limit` checks since `since` that moved a named alert's state or failed, with
    their total, or None when the platform does not own the alert. With `copies_before`, the checks
    copied from the source's own history are read from before `since` too.

    Raises when ClickHouse fails, so a caller can fall back to what it shows without the platform.
    """
    return platform_reads.notable_checks_by_public_id(
        team_id=team_id, public_id=public_id, since=since, limit=limit, copies_before=copies_before
    )


def control_changes_by_public_id(
    *, team_id: int, public_id: UUID, kinds: Collection[ControlChangeKind], limit: int
) -> PlatformControlChangePage | None:
    """The newest `limit` control-plane changes of `kinds` to a named alert, with their total and the
    time of the oldest change of any kind, or None when the platform does not own the alert.

    Raises when ClickHouse fails, so a caller can fall back to what it shows without the platform.
    """
    return platform_reads.control_changes_by_public_id(team_id=team_id, public_id=public_id, kinds=kinds, limit=limit)


def alert_list_history(
    *, team_id: int, configuration_ids: Collection[UUID], since: datetime, until: datetime
) -> PlatformAlertListHistory:
    """Each configuration's newest check, its state changes across every group, and its control-plane
    changes in `[since, until)`, keyed by configuration id.

    Raises when ClickHouse fails, so a caller can show the list without them.
    """
    return platform_reads.alert_list_history(
        team_id=team_id, configuration_ids=configuration_ids, since=since, until=until
    )


def alert_events(*, team_id: int, configuration_id: UUID, since: datetime, limit: int) -> PlatformAlertEvents:
    """A configuration's notable checks across every group and its control-plane changes since `since`,
    each newest first. Raises when ClickHouse fails."""
    return platform_reads.alert_events(team_id=team_id, configuration_id=configuration_id, since=since, limit=limit)


def copy_legacy_histories(
    *,
    source_kind: SourceKind,
    team_ids: Collection[int] | None,
    alert_ids: Callable[[int], Iterable[UUID]],
    legacy_history: Callable[[int, UUID], LegacyAlertHistory],
    apply: bool,
) -> LegacyHistoryCopyRun:
    """Copies a source's own history of each alert `alert_ids` names into the platform's history,
    skipping what an earlier run copied and what the platform recorded itself. Writes nothing unless
    `apply`. Every team with a copy of the source's alerts when `team_ids` is None."""
    return legacy_history_copy.copy_team_histories(
        team_ids=team_ids if team_ids is not None else team_ids_with_copies(source_kind),
        alert_ids=alert_ids,
        legacy_history=legacy_history,
        apply=apply,
    )


def switch_off_legacy_rows(
    *,
    source_kind: SourceKind,
    team_ids: Collection[int] | None,
    switch_off: Callable[[int, Sequence[UUID], bool], int],
    batch_size: int,
    apply: bool,
) -> LegacyRowSwitchOffRun:
    """Hands `switch_off` each team's platform-owned alerts of the source, `batch_size` source row ids at
    a time, for it to switch off the rows that are on. Writes nothing unless `apply`. Every team with a
    copy of the source's alerts when `team_ids` is None."""
    return legacy_row_switch_off.switch_off_team_rows(
        source_kind=source_kind.value,
        team_ids=team_ids if team_ids is not None else team_ids_with_copies(source_kind),
        switch_off=switch_off,
        batch_size=batch_size,
        apply=apply,
    )


def control_history_by_public_id(
    *, team_id: int, public_ids: Collection[UUID], since: datetime, until: datetime
) -> dict[UUID, PlatformControlHistory]:
    """The control-plane changes in `[since, until)` of each named alert the platform owns, keyed by its
    public id, with when its oldest kept change happened and its newest enable or disable before `since`.

    Raises when ClickHouse fails, so a caller can fall back to what it shows without the platform.
    """
    return platform_reads.control_history_by_public_id(team_id=team_id, public_ids=public_ids, since=since, until=until)


def state_timeline(
    *,
    history: PlatformAlertHistory | None,
    control: PlatformControlHistory | None,
    current_group_states: Mapping[str, PlatformAlertState],
    current_enabled: bool,
    snooze_until: datetime | None,
    window: tuple[datetime, datetime],
) -> tuple[StateInterval, ...]:
    """An alert's state over `window` from its check history and control-plane changes, oldest first."""
    return state_timeline_logic.state_timeline(
        history=history,
        control=control,
        current_group_states=current_group_states,
        current_enabled=current_enabled,
        snooze_until=snooze_until,
        window=window,
    )


def update_configuration(
    *,
    team_id: int,
    source_kinds: Sequence[str],
    configuration_id: UUID,
    change: Callable[[PlatformAlertConfigurationEdit], PlatformAlertConfigurationEdit],
    snooze_until: datetime | None = None,
    snooze_changed: bool = False,
    cadence: PlatformAlertUpsert | None = None,
    rescheduled: bool = False,
    source_checked: bool = False,
    check_interval_minutes: int | None = None,
) -> PlatformAlertConfigurationView | None:
    """Applies an edit to a configuration the platform owns, or None when the caller cannot read it.
    With `snooze_changed`, `snooze_until` becomes the whole alert's mute, and None clears it.

    For an alert with no source row, `cadence` and `rescheduled` write its schedule as
    `update_owned_copy` writes a copy's. Its kind's `native_edit_guard` refuses what only the
    source's API may change, unless `source_checked` says the source's API made the edit. Such an
    alert can instead take `check_interval_minutes`, one of the cadences its kind offers a create.

    Raises `PlatformAlertNotEditable` for a configuration its source owns, and
    `InvalidPlatformAlertEdit` for an edit its source kind rejects.
    """
    return platform_writes.update_configuration(
        team_id=team_id,
        source_kinds=source_kinds,
        configuration_id=configuration_id,
        change=change,
        snooze_until=snooze_until,
        snooze_changed=snooze_changed,
        cadence=cadence,
        rescheduled=rescheduled,
        source_checked=source_checked,
        check_interval_minutes=check_interval_minutes,
    )


def create_configuration(
    *,
    team_id: int,
    source_kind: SourceKind,
    edit: PlatformAlertConfigurationEdit,
    created_by_id: int | None,
    natively: bool | None = None,
) -> PlatformAlertConfigurationView:
    """Creates an alert the platform owns, with its source's own row when the source keeps one. With
    `natively`, the caller decides whether that row is skipped.

    Raises `PlatformAlertNotEditable` for a kind the API cannot create, `InvalidPlatformAlertEdit` for
    settings its source kind rejects, and `PlatformAlertCreateRefused` when the source refuses.
    """
    return platform_writes.create_configuration(
        team_id=team_id, source_kind=source_kind, edit=edit, created_by_id=created_by_id, natively=natively
    )


def snooze_group(
    *,
    team_id: int,
    source_kinds: Sequence[str],
    configuration_id: UUID,
    grouping_key: str,
    snooze_until: datetime | None,
) -> PlatformAlertSnapshot | None:
    """Mutes one group of a configuration the platform owns until `snooze_until`, or clears the mute
    when it is None. Returns the group, or None when the caller cannot read the configuration.

    Raises `PlatformAlertNotEditable` for a configuration its source owns, `UnknownPlatformAlertGroup`
    for a key with no instance, and `InvalidPlatformAlertEdit` for a time not in the future or an
    alert that is not grouped.
    """
    return platform_writes.snooze_group(
        team_id=team_id,
        source_kinds=source_kinds,
        configuration_id=configuration_id,
        grouping_key=grouping_key,
        snooze_until=snooze_until,
    )


def update_owned_copy(
    *,
    team_id: int,
    legacy_configuration_id: UUID,
    change: Callable[[PlatformAlertConfigurationEdit], PlatformAlertConfigurationEdit],
    snooze_until: datetime | None = None,
    snooze_changed: bool = False,
    cadence: PlatformAlertUpsert | None = None,
    rescheduled: bool = False,
    at: datetime | None = None,
    first_enabled_at: datetime | None = None,
    created_by_id: int | None = None,
) -> None:
    """Applies an edit a source made to its own row onto the copy the platform owns. When `cadence`
    changes the copy's cadence, or `rescheduled` says the source moved its own due time, the copy is
    next due at the cadence's `next_check_at`. `at` is when the source made the edit, taken before
    it wrote any history row of its own, so the platform's row of the same change is no later.
    `first_enabled_at` is when the source row was first turned on, which the copy takes.
    `created_by_id` is the row's creator, which the copy's checks run as.

    Raises `InvalidPlatformAlertEdit` for an edit the source kind's schema rejects.
    """
    platform_writes.update_owned_copy(
        team_id=team_id,
        legacy_configuration_id=legacy_configuration_id,
        change=change,
        snooze_until=snooze_until,
        snooze_changed=snooze_changed,
        cadence=cadence,
        rescheduled=rescheduled,
        at=at,
        first_enabled_at=first_enabled_at,
        created_by_id=created_by_id,
    )


def assign_native_creator(
    *, team_id: int, source_kinds: Sequence[str], configuration_id: UUID, created_by_id: int
) -> bool:
    """Makes `created_by_id` the creator of a configuration the platform holds, which its checks run as:
    one whose source keeps no row, or a copy the platform owns. False when there is no such configuration."""
    return platform_writes.assign_native_creator(
        team_id=team_id, source_kinds=source_kinds, configuration_id=configuration_id, created_by_id=created_by_id
    )


def delete_configuration(*, team_id: int, source_kinds: Sequence[str], configuration_id: UUID) -> bool:
    """Deletes a configuration the platform owns, with its source's own row. False when the caller
    cannot read it.

    Raises `PlatformAlertNotEditable` for a configuration its source owns, or of a kind the API cannot delete.
    """
    return platform_writes.delete_configuration(
        team_id=team_id, source_kinds=source_kinds, configuration_id=configuration_id
    )


def create_organization_configuration(
    *,
    organization_id: UUID,
    team_id: int,
    source_kind: SourceKind,
    settings: OrganizationAlertSettings,
    created_by_id: int | None,
) -> PlatformAlertConfigurationView:
    """Creates an alert that belongs to an organization, with `team_id` as its home team. The caller
    checks that its user may write the organization's alerts.

    Raises `PlatformAlertNotEditable` for a kind not in `ORGANIZATION_SOURCE_KINDS` or with no native
    lifecycle, `InvalidPlatformAlertEdit` for a team outside the organization or settings the kind
    rejects, and `PlatformAlertCreateRefused` when the source refuses.
    """
    return organization_alerts.create_configuration(
        organization_id=organization_id,
        team_id=team_id,
        source_kind=source_kind,
        settings=settings,
        created_by_id=created_by_id,
    )


def list_organization_configurations(
    *, organization_id: UUID, source_kind: SourceKind, limit: int, offset: int
) -> PlatformAlertConfigurationPage:
    """One page of an organization's alerts of `source_kind`, newest first, with the total behind it.

    Raises `PlatformAlertNotEditable` for a kind not in `ORGANIZATION_SOURCE_KINDS`.
    """
    return organization_alerts.list_configurations(
        organization_id=organization_id, source_kind=source_kind, limit=limit, offset=offset
    )


def get_organization_configuration(
    *, organization_id: UUID, source_kind: SourceKind, configuration_id: UUID
) -> PlatformAlertConfigurationView | None:
    """One of an organization's alerts, or None when the organization has no such alert.

    Raises `PlatformAlertNotEditable` for a kind not in `ORGANIZATION_SOURCE_KINDS`.
    """
    return organization_alerts.get_configuration(
        organization_id=organization_id, source_kind=source_kind, configuration_id=configuration_id
    )


def update_organization_configuration(
    *,
    organization_id: UUID,
    source_kind: SourceKind,
    configuration_id: UUID,
    change: Callable[[OrganizationAlertSettings], OrganizationAlertSettings],
) -> PlatformAlertConfigurationView | None:
    """Applies `change` to one of an organization's alerts under its row lock, or None when the
    organization has no such alert.

    Raises `PlatformAlertNotEditable` for a kind not in `ORGANIZATION_SOURCE_KINDS`.
    Raises `InvalidPlatformAlertEdit` for settings the kind rejects.
    """
    return organization_alerts.update_configuration(
        organization_id=organization_id, source_kind=source_kind, configuration_id=configuration_id, change=change
    )


def mute_organization_configuration(
    *, organization_id: UUID, source_kind: SourceKind, configuration_id: UUID, until: datetime | None
) -> PlatformAlertConfigurationView | None:
    """Mutes one of an organization's alerts until `until`, or clears the mute when it is None. It is
    the platform API's whole-alert snooze: an open firing ends, and the next check waits for the
    mute to end. None when the organization has no such alert.

    Raises `PlatformAlertNotEditable` for a kind not in `ORGANIZATION_SOURCE_KINDS`.
    Raises `InvalidPlatformAlertEdit` for an `until` in the past or more than 30 days ahead.
    """
    return organization_alerts.mute_configuration(
        organization_id=organization_id, source_kind=source_kind, configuration_id=configuration_id, until=until
    )


def delete_organization_configuration(
    *, organization_id: UUID, source_kind: SourceKind, configuration_id: UUID
) -> bool:
    """Deletes one of an organization's alerts after sending the resolves of its open firings. False
    when the organization has no such alert. Call it outside any transaction.

    Raises `PlatformAlertNotEditable` for a kind not in `ORGANIZATION_SOURCE_KINDS`.
    """
    return organization_alerts.delete_configuration(
        organization_id=organization_id, source_kind=source_kind, configuration_id=configuration_id
    )


def organization_home_team_ids(
    *, organization_id: UUID, source_kind: SourceKind, configuration_ids: Collection[UUID]
) -> dict[UUID, int]:
    """The home team of each named alert of the organization, which its destinations and history
    are kept under. An id of another organization is left out.

    Raises `PlatformAlertNotEditable` for a kind not in `ORGANIZATION_SOURCE_KINDS`.
    """
    return organization_alerts.home_team_ids(
        organization_id=organization_id, source_kind=source_kind, configuration_ids=configuration_ids
    )


def delete_copy(*, team_id: int, legacy_configuration_id: UUID, owner: PlatformAlertOwner | None = None) -> bool:
    """Deletes the copy of a source alert with the source row, in its transaction or after it
    commits. With `owner`, only a copy that stack owns.

    True when the copy was the platform's: its HogFunction destinations went with it, and the source
    must not remove them again.
    """
    return platform_writes.delete_copy(team_id=team_id, legacy_configuration_id=legacy_configuration_id, owner=owner)


def delete_owned_configuration(*, team_id: int, configuration_id: UUID) -> None:
    """Deletes a configuration the platform owns whose source row is gone or never existed, after
    sending the resolves of its open firings. Call it outside any transaction."""
    platform_writes.delete_owned_configuration(team_id=team_id, configuration_id=configuration_id)


def delete_orphaned_shadow_copies(
    *,
    source_kind: SourceKind,
    existing_source_ids: Callable[[Collection[UUID]], Collection[UUID]],
    dry_run: bool,
) -> int:
    """Deletes the shadow copies of `source_kind` whose source row is gone, and returns the count.
    `existing_source_ids` returns which of the given source row ids still exist."""
    return platform_writes.delete_orphaned_shadow_copies(
        source_kind=source_kind, existing_source_ids=existing_source_ids, dry_run=dry_run
    )


def fill_missing_creators(
    *, source_kind: SourceKind, creators_of: Callable[[Collection[UUID]], Mapping[UUID, int]], dry_run: bool
) -> int:
    """Copies `created_by` from the source rows onto the copies of `source_kind` that have none, and
    returns the count. `creators_of` maps the given source row ids to their creators' user ids."""
    return platform_writes.fill_missing_creators(source_kind=source_kind, creators_of=creators_of, dry_run=dry_run)


def team_ids_with_copies(source_kind: SourceKind) -> tuple[int, ...]:
    """The teams with a copy of `source_kind`, for a backfill that runs team by team."""
    return platform_reads.team_ids_with_copies(source_kind.value)


def match_first_enabled_at(
    *,
    source_kind: SourceKind,
    team_id: int,
    first_enabled_of: Callable[[Collection[UUID]], Mapping[UUID, datetime]],
    dry_run: bool,
) -> int:
    """Sets `first_enabled_at` on the team's copies of `source_kind` to their source rows', where the
    two differ, and returns the count. `first_enabled_of` maps the given source row ids to when each
    was first turned on."""
    return platform_writes.match_first_enabled_at(
        source_kind=source_kind, team_id=team_id, first_enabled_of=first_enabled_of, dry_run=dry_run
    )


def match_created_at(
    *,
    source_kind: SourceKind,
    team_id: int,
    created_at_of: Callable[[Collection[UUID]], Mapping[UUID, datetime]],
    dry_run: bool,
) -> int:
    """Sets `created_at` on the team's copies of `source_kind` to their source rows', where the two
    differ, and returns the count. `created_at_of` maps the given source row ids to when each was created."""
    return platform_writes.match_created_at(
        source_kind=source_kind, team_id=team_id, created_at_of=created_at_of, dry_run=dry_run
    )


def close_owned_firings_now(*, team_id: int, legacy_configuration_id: UUID) -> None:
    """Ends the firings of a copy the platform owns and sends their incident resolves before returning,
    for a delete that is about to remove the destinations."""
    platform_writes.close_owned_firings_now(team_id=team_id, legacy_configuration_id=legacy_configuration_id)


def create_alert_destinations(
    *, team_id: int, configuration_id: UUID, destinations: Sequence[NewAlertDestination]
) -> tuple[StoredAlertDestination, ...]:
    """Adds destinations to one alert, all or none. Raises `AlertDestinationValidationError` on a refused one.
    A destination added while the alert fires hears the firing."""
    return destination_handoff.create_alert_destinations(
        team_id=team_id, configuration_id=configuration_id, destinations=destinations
    )


def record_source_destination(
    *,
    team_id: int,
    public_id: UUID,
    data: AlertDestinationData,
    event_kinds: Collection[AlertEventKind],
    hog_function_ids: Collection[UUID],
    hog_function_groups: Sequence[AlertDestinationGroup],
    enabled: bool = True,
    keeps_legacy_webhook_body: bool = False,
    only_while_platform_owned: bool = False,
) -> StoredAlertDestination | None:
    """Adds the `AlertDestination` row for a destination a source has just written as HogFunctions, in the
    caller's transaction. `hog_function_groups` are the alert's HogFunction destinations, from the source. Raises `AlertDestinationValidationError` when the alert already sends there.
    None when the platform has no alert under `public_id`. With `keeps_legacy_webhook_body`, a webhook row
    sends its source's legacy body whatever the team's webhook body flags say. With `only_while_platform_owned`,
    also None unless the platform evaluates the alert, checked under the lock a handback takes."""
    return alert_destinations.record_source_destination(
        team_id=team_id,
        public_id=public_id,
        data=data,
        event_kinds=event_kinds,
        hog_function_ids=hog_function_ids,
        hog_function_groups=hog_function_groups,
        enabled=enabled,
        keeps_legacy_webhook_body=keeps_legacy_webhook_body,
        only_while_platform_owned=only_while_platform_owned,
    )


def standalone_destination_counts(*, team_id: int, public_ids: Collection[UUID]) -> dict[UUID, int]:
    """How many enabled destination rows of each alert no live HogFunction stands behind, by public id,
    leaving out subscribers. A source adds its live HogFunction destinations to count each destination once.
    An alert with none is missing from the result."""
    return alert_destinations.standalone_destination_counts(team_id=team_id, public_ids=public_ids)


def standalone_destination_types(*, team_id: int, public_ids: Collection[UUID]) -> dict[UUID, frozenset[str]]:
    """The types of the destinations `standalone_destination_counts` counts, by public id. A source adds
    the types of its live HogFunction destinations. An alert with none is missing from the result."""
    return alert_destinations.standalone_destination_types(team_id=team_id, public_ids=public_ids)


def list_source_destinations(
    *, team_id: int, public_id: UUID, hog_function_groups: Sequence[AlertDestinationGroup]
) -> tuple[SourceDestination, ...]:
    """An alert's destinations as its source's page shows them, HogFunction groups and rows merged."""
    return alert_destinations.list_source_destinations(
        team_id=team_id, public_id=public_id, hog_function_groups=hog_function_groups
    )


def source_destinations_without_hog_functions(*, team_id: int, public_id: UUID) -> tuple[StoredAlertDestination, ...]:
    """The alert's non-subscriber rows that copy no live HogFunction, which its source cannot send to."""
    return alert_destinations.source_destinations_without_hog_functions(team_id=team_id, public_id=public_id)


def link_source_destination(*, team_id: int, destination_id: UUID, hog_function_ids: Collection[UUID]) -> None:
    """Records that the row copies these HogFunctions, so delivery skips it while any of them exists."""
    alert_destinations.link_source_destination(
        team_id=team_id, destination_id=destination_id, hog_function_ids=hog_function_ids
    )


def delete_source_destination_rows(
    *, team_id: int, public_id: UUID, destination_ids: Collection[UUID], hog_function_ids: Collection[UUID]
) -> DeletedSourceDestinations:
    """Deletes the alert's rows named or copying `hog_function_ids`, and returns what went."""
    return alert_destinations.delete_source_destination_rows(
        team_id=team_id, public_id=public_id, destination_ids=destination_ids, hog_function_ids=hog_function_ids
    )


def copied_by_source_rows(*, team_id: int, public_id: UUID, hog_function_ids: Collection[UUID]) -> frozenset[UUID]:
    """The ids among `hog_function_ids` that one of the alert's rows copies, deleted HogFunctions included."""
    return alert_destinations.copied_by_source_rows(
        team_id=team_id, public_id=public_id, hog_function_ids=hog_function_ids
    )


def set_subscriber_destinations(
    *,
    team_id: int,
    public_id: UUID,
    user_ids: Collection[int],
    event_kinds: Collection[AlertEventKind],
    in_app_resource_type: str,
    in_app_resource_id: str,
) -> bool:
    """Replaces the email and in-app destinations that name the alert's subscribers. False when the
    platform has no alert under `public_id`, such as an insight alert never copied."""
    return alert_destinations.set_subscriber_destinations(
        team_id=team_id,
        public_id=public_id,
        user_ids=user_ids,
        event_kinds=event_kinds,
        in_app_resource_type=in_app_resource_type,
        in_app_resource_id=in_app_resource_id,
    )


def remove_subscriber(*, team_ids: Collection[int], user_id: int) -> int:
    """Takes a user who left an organization out of every subscriber destination of its teams' alerts,
    and returns how many alerts named them."""
    return alert_destinations.remove_subscriber(team_ids=team_ids, user_id=user_id)


def subscriber_user_ids_by_public_id(*, team_id: int, public_ids: Collection[UUID]) -> dict[UUID, tuple[int, ...]]:
    """The subscribers each alert's destinations name, by public id. An alert with no subscriber
    destination is left out, which is not the same as one whose subscribers all left."""
    return alert_destinations.subscriber_user_ids_by_public_id(team_id=team_id, public_ids=public_ids)


def list_alert_destinations(*, team_id: int, configuration_id: UUID) -> tuple[StoredAlertDestination, ...]:
    return alert_destinations.list_alert_destinations(team_id=team_id, configuration_id=configuration_id)


def destination_types_by_configuration(
    *, team_id: int, configuration_ids: Collection[UUID]
) -> dict[UUID, tuple[str, ...]]:
    """The types of each named configuration's enabled destinations, for an alert list. A configuration
    with none is left out."""
    return alert_destinations.destination_types_by_configuration(team_id=team_id, configuration_ids=configuration_ids)


def lock_source_configuration(*, team_id: int, public_id: UUID) -> None:
    """Locks the alert's platform copy in the caller's transaction, before its destinations change."""
    alert_destinations.lock_source_configuration(team_id=team_id, public_id=public_id)


def has_firing_instance(*, team_id: int, public_id: UUID) -> bool:
    """Whether any instance of the alert is inside a firing, even when its last check errored."""
    return alert_destinations.has_firing_instance(team_id=team_id, public_id=public_id)


def lock_source_destination_row(
    *, team_id: int, public_id: UUID, destination_id: UUID
) -> StoredAlertDestination | None:
    """One of the alert's rows, locked in the caller's transaction. None when it is gone or not the alert's."""
    return alert_destinations.lock_source_destination_row(
        team_id=team_id, public_id=public_id, destination_id=destination_id
    )


def restore_source_destination(
    *,
    team_id: int,
    public_id: UUID,
    data: AlertDestinationData,
    event_kinds: Collection[AlertEventKind],
    enabled: bool,
    retired_hog_function_ids: Collection[UUID],
    hog_function_groups: Sequence[AlertDestinationGroup],
) -> StoredAlertDestination:
    """Makes the destination's row send its standard message once the caller has retired its HogFunctions,
    keeping the row's id, or adds a row when it has none. Raises `AlertDestinationValidationError` when the
    platform does not evaluate the alert."""
    return alert_destinations.restore_source_destination(
        team_id=team_id,
        public_id=public_id,
        data=data,
        event_kinds=event_kinds,
        enabled=enabled,
        retired_hog_function_ids=retired_hog_function_ids,
        hog_function_groups=hog_function_groups,
    )


def refresh_source_destination(
    *,
    team_id: int,
    public_id: UUID,
    data: AlertDestinationData,
    event_kinds: Collection[AlertEventKind],
    hog_function_ids: Collection[UUID],
    hog_function_groups: Sequence[AlertDestinationGroup],
    enabled: bool,
    keeps_legacy_webhook_body: bool,
) -> StoredAlertDestination | None:
    """Rewrites the one row that copies `hog_function_ids` from their live settings, keeping its id, in the
    caller's transaction. None when no row or more than one row copies them. Raises
    `AlertDestinationValidationError` when the alert already sends there through another destination."""
    return alert_destinations.refresh_source_destination(
        team_id=team_id,
        public_id=public_id,
        data=data,
        event_kinds=event_kinds,
        hog_function_ids=hog_function_ids,
        hog_function_groups=hog_function_groups,
        enabled=enabled,
        keeps_legacy_webhook_body=keeps_legacy_webhook_body,
    )


def delete_rows_copying(*, team_id: int, hog_function_ids: Collection[UUID]) -> int:
    """Deletes the `AlertDestination` rows that copy any of these HogFunctions, and returns how many."""
    return alert_destinations.delete_rows_copying(team_id=team_id, hog_function_ids=hog_function_ids)


def validate_destination_data(data: AlertDestinationData) -> None:
    """Raises `AlertDestinationValidationError` when the platform would refuse to send to this destination."""
    alert_destinations.validate_destination_data(data)


def redact_destination_data(data: AlertDestinationData) -> AlertDestinationData:
    """A destination's configuration without the parts that are a credential, for showing it."""
    return alert_destinations.redact_destination_data(data)


def has_incident_destination(*, team_id: int, configuration_id: UUID) -> bool:
    """Whether an enabled incident manager may follow the alert: one of its own, when the platform owns
    its destinations, or any enabled route of the team to an enabled incident receiver. The route check
    ignores the alert's labels, so it is team-wide, and delivery decides per group."""
    return alert_destinations.has_incident_destination(
        team_id=team_id, configuration_id=configuration_id
    ) or alert_routes.routes_reach_incident_receiver(team_id=team_id)


def destination_hears_kind(
    *, team_id: int, configuration_id: UUID, destination_type: DestinationType, event_kind: AlertEventKind
) -> bool:
    """Whether an enabled destination of this type that the platform keeps for the alert sends this kind."""
    return alert_destinations.hears_kind(
        team_id=team_id, configuration_id=configuration_id, destination_type=destination_type, event_kind=event_kind
    )


def delete_alert_destinations(
    *, team_id: int, configuration_id: UUID, destination_ids: Collection[UUID]
) -> dict[UUID, str]:
    """Deletes the named destinations of one alert, and returns the type of each one it deleted, by id.
    An id of another alert is left alone. An incident manager deleted while the alert fires hears the resolve."""
    return destination_handoff.delete_alert_destinations(
        team_id=team_id, configuration_id=configuration_id, destination_ids=destination_ids
    )


def recent_destination_sends(
    *, team_id: int, destination_ids: Collection[str], limit: int
) -> tuple[DestinationSend, ...]:
    """The newest sends to the named destination HogFunctions, on both delivery paths, newest first."""
    return destination_sends.recent_destination_sends(team_id=team_id, destination_ids=destination_ids, limit=limit)


def list_alert_receivers(*, team_id: int, ids: Collection[UUID] | None = None) -> tuple[StoredAlertReceiver, ...]:
    """Every receiver on the team, or only those with these ids."""
    return alert_routing.list_receivers(team_id=team_id, ids=ids)


def create_alert_receiver(*, team_id: int, edit: AlertReceiverEdit) -> StoredAlertReceiver:
    """Raises `AlertDestinationValidationError` on a refused receiver."""
    return alert_routing.create_receiver(team_id=team_id, edit=edit)


def update_alert_receiver(*, team_id: int, receiver_id: UUID, edit: AlertReceiverEdit) -> StoredAlertReceiver:
    """Raises `UnknownAlertRouting` for an id the team has no receiver with."""
    return alert_routing.update_receiver(team_id=team_id, receiver_id=receiver_id, edit=edit)


def delete_alert_receiver(*, team_id: int, receiver_id: UUID) -> None:
    """Deletes the receiver and its routes. Raises `UnknownAlertRouting` for an id the team has no receiver with."""
    alert_routing.delete_receiver(team_id=team_id, receiver_id=receiver_id)


def list_alert_routes(*, team_id: int) -> tuple[StoredAlertRoute, ...]:
    return alert_routing.list_routes(team_id=team_id)


def matching_alert_routes(*, team_id: int, labels: Mapping[str, str]) -> tuple[StoredAlertRoute, ...]:
    """The routes delivery would send an alert with these labels through, in the order it reads them."""
    return alert_routing.matching_routes(team_id=team_id, labels=labels)


def create_alert_route(*, team_id: int, edit: AlertRouteEdit) -> StoredAlertRoute:
    return alert_routing.create_route(team_id=team_id, edit=edit)


def update_alert_route(*, team_id: int, route_id: UUID, edit: AlertRouteEdit) -> StoredAlertRoute:
    """Raises `UnknownAlertRouting` for an id the team has no route with."""
    return alert_routing.update_route(team_id=team_id, route_id=route_id, edit=edit)


def delete_alert_route(*, team_id: int, route_id: UUID) -> None:
    """Raises `UnknownAlertRouting` for an id the team has no route with."""
    alert_routing.delete_route(team_id=team_id, route_id=route_id)
