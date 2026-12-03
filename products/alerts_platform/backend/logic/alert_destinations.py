"""An alert's `AlertDestination` rows. Delivery sends to them beside any HogFunctions the alert has.

The one write path for `AlertDestination`. Each source's alert page and the central page call it
through the facade, so a destination is valid or refused the same way wherever it is edited.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from typing import Final, cast
from urllib.parse import urlsplit
from uuid import UUID

from django.db import models, transaction

from products.alerts_platform.backend.delivery.addresses import refused_destination
from products.alerts_platform.backend.delivery.destinations import copies_of_live_hog_functions
from products.alerts_platform.backend.facade.contracts import (
    DESTINATION_EVENT_KINDS,
    AlertDestinationData,
    AlertDestinationGroup,
    AlertDestinationValidationError,
    AlertEventKind,
    DeletedSourceDestinations,
    DestinationType,
    LinkedHogFunctionRetirer,
    NewAlertDestination,
    SourceDestination,
    SourceKind,
    StoredAlertDestination,
)
from products.alerts_platform.backend.facade.enums import PlatformAlertOwner, PlatformAlertState
from products.alerts_platform.backend.logic import source_configs
from products.alerts_platform.backend.models import AlertDestination, PlatformAlert, PlatformAlertConfiguration

_retirer: LinkedHogFunctionRetirer | None = None


def register_linked_hog_function_retirer(retirer: LinkedHogFunctionRetirer) -> None:
    global _retirer
    if _retirer is not None and _retirer is not retirer:
        raise RuntimeError("A different HogFunction retirer is already registered.")
    _retirer = retirer


def retire_linked_hog_functions(
    *, team_id: int, configuration: PlatformAlertConfiguration, rows: Collection[AlertDestination]
) -> None:
    """Retires the HogFunctions that `rows` link to, which a person made by customizing a row. Call it in
    the transaction that deletes the rows, so a delete that fails keeps them.

    Without this, a customized HogFunction outlives its row and keeps sending for the alert.
    """
    linked = {hog_function_id for row in rows for hog_function_id in row.legacy_hog_function_ids}
    if not linked:
        return
    # Raise rather than skip. A missing registration would leave the HogFunctions sending, and nothing would report it.
    if _retirer is None:
        raise RuntimeError("No HogFunction retirer is registered. products.alerts registers one in its ready().")
    _retirer(team_id=team_id, alert_id=configuration.destination_alert_id, hog_function_ids=linked)


# The destination types that open and close incidents rather than post messages.
INCIDENT_DESTINATION_TYPES: Final = frozenset({DestinationType.PAGERDUTY, DestinationType.INCIDENT_IO})

_REQUIRED_FIELDS: Final[dict[DestinationType, tuple[str, ...]]] = {
    DestinationType.SLACK: ("slack_workspace_id", "slack_channel_id"),
    DestinationType.WEBHOOK: ("webhook_url",),
    DestinationType.TEAMS: ("webhook_url",),
    DestinationType.DISCORD: ("webhook_url",),
    DestinationType.PAGERDUTY: ("pagerduty_routing_key",),
    DestinationType.INCIDENT_IO: ("incident_io_alert_source_config_id", "incident_io_secret"),
    DestinationType.EMAIL: ("email_addresses",),
    DestinationType.IN_APP: (),
}


def _is_text(value: object) -> bool:
    return isinstance(value, str)


def _is_uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _is_id(value: object) -> bool:
    # A bool is an int in Python, but never a valid id.
    return isinstance(value, int) and not isinstance(value, bool)


def _is_list_of(check: Callable[[object], bool]) -> Callable[[object], bool]:
    return lambda value: isinstance(value, list) and all(check(item) for item in value)


_FIELD_CHECKS: Final[dict[str, Callable[[object], bool]]] = {
    "slack_workspace_id": _is_id,
    "slack_channel_id": _is_text,
    "webhook_url": _is_text,
    "pagerduty_routing_key": _is_text,
    "incident_io_alert_source_config_id": _is_text,
    "incident_io_secret": _is_text,
    "email_addresses": _is_list_of(_is_text),
    "email_user_ids": _is_list_of(_is_id),
    "email_role_ids": _is_list_of(_is_text),
    "in_app_user_ids": _is_list_of(_is_id),
    "in_app_role_ids": _is_list_of(_is_uuid),
}

# A label a person sees. Two destinations that differ only here send to the same place.
_DISPLAY_ONLY_FIELDS: Final = frozenset({"slack_channel_name"})


def create_alert_destinations(
    *,
    team_id: int,
    configuration_id: UUID,
    destinations: Sequence[NewAlertDestination],
    hog_function_groups: Sequence[AlertDestinationGroup] = (),
) -> tuple[StoredAlertDestination, ...]:
    """Adds the destinations to one configuration, all or none.

    A destination that sends where one of the alert's `hog_function_groups` already sends is refused too,
    unless it copies that group.
    """
    for destination in destinations:
        _validate(destination)
    with transaction.atomic():
        # Locked, so two adds of the same destination cannot both pass the duplicate check.
        configuration = (
            PlatformAlertConfiguration.objects.for_team(team_id).select_for_update().get(id=configuration_id)
        )
        _refuse_incidents_the_source_never_sends(configuration.source_kind, configuration.alert_kind, destinations)
        _refuse_duplicates(team_id, configuration.id, destinations, hog_function_groups)
        rows = [
            AlertDestination.objects.for_team(team_id).create(
                team_id=team_id,
                configuration=configuration,
                type=destination.data["type"],
                config=dict(destination.data),
                event_kinds=[kind.value for kind in destination.event_kinds],
                enabled=destination.enabled,
                legacy_hog_function_ids=list(destination.legacy_hog_function_ids),
                keeps_legacy_webhook_body=destination.keeps_legacy_webhook_body,
            )
            for destination in destinations
        ]
    return tuple(_stored(row) for row in rows)


def list_alert_destinations(*, team_id: int, configuration_id: UUID) -> tuple[StoredAlertDestination, ...]:
    return tuple(
        _stored(row)
        for row in AlertDestination.objects.for_team(team_id)
        .filter(configuration_id=configuration_id)
        .order_by("created_at", "id")
    )


def destination_types_by_configuration(
    *, team_id: int, configuration_ids: Collection[UUID]
) -> dict[UUID, tuple[str, ...]]:
    """The types of each named configuration's enabled destinations, in one query. A configuration with
    none is left out."""
    types: dict[UUID, list[str]] = {}
    for configuration_id, destination_type in (
        AlertDestination.objects.for_team(team_id)
        .filter(configuration_id__in=configuration_ids, enabled=True)
        .order_by("created_at", "id")
        .values_list("configuration_id", "type")
    ):
        if destination_type not in types.setdefault(configuration_id, []):
            types[configuration_id].append(destination_type)
    return {configuration_id: tuple(found) for configuration_id, found in types.items()}


def delete_alert_destinations(
    *, team_id: int, configuration_id: UUID, destination_ids: Collection[UUID]
) -> dict[UUID, str]:
    """Deletes the named destinations of one configuration, with the HogFunctions they link to, and returns
    the type of each one it deleted, by id.

    An id of another configuration is left alone, so a caller cannot reach past the alert it checked access to.
    The rows are locked before the delete, so of two concurrent deletes only the first returns a row.
    """
    with transaction.atomic():
        # The configuration before its rows and their HogFunctions, the order an alert delete locks them
        # in. Locking the rows first could deadlock against a concurrent delete of the whole alert.
        configuration = (
            PlatformAlertConfiguration.objects.for_team(team_id).select_for_update().filter(id=configuration_id).first()
        )
        named = AlertDestination.objects.for_team(team_id).filter(
            configuration_id=configuration_id, id__in=destination_ids
        )
        locked = list(named.select_for_update())
        if locked and configuration is not None:
            retire_linked_hog_functions(team_id=team_id, configuration=configuration, rows=locked)
        named.filter(id__in=[row.id for row in locked]).delete()
    return {row.id: row.type for row in locked}


def enabled_alert_destinations(*, team_id: int, configuration_id: UUID) -> tuple[StoredAlertDestination, ...]:
    """The destinations delivery sends to. A disabled one is left out before its address is decrypted."""
    return tuple(
        _stored(row)
        for row in AlertDestination.objects.for_team(team_id)
        .filter(configuration_id=configuration_id, enabled=True)
        .order_by("created_at", "id")
    )


def delivery_test_destinations(*, team_id: int, public_id: UUID) -> tuple[StoredAlertDestination, ...]:
    """The rows a test message goes to: enabled ones that hear firings, on an alert the platform sends.

    Subscriber rows are left out, because the source reaches its subscribers itself, and incident
    managers, because a test pages nobody. A row that copies a live HogFunction is left to it, so a
    test that also triggers the HogFunctions reaches that destination once."""
    rows = [
        _stored(row)
        for row in AlertDestination.objects.for_team(team_id)
        .filter(
            configuration__in=_configurations_by_public_id(team_id, public_id).filter(
                owner=PlatformAlertOwner.PLATFORM
            ),
            enabled=True,
        )
        .exclude(type__in=list(INCIDENT_DESTINATION_TYPES))
        .exclude(type=DestinationType.EMAIL, configuration__source_kind=SourceKind.ERROR_TRACKING)
        .order_by("created_at", "id")
        if not _names_subscribers(row)
    ]
    rows = [row for row in rows if AlertEventKind.FIRING in row.event_kinds]
    copies = copies_of_live_hog_functions(
        team_id=team_id, copied_by_row={row.id: row.legacy_hog_function_ids for row in rows}
    )
    return tuple(row for row in rows if row.id not in copies)


def standalone_destination_counts(*, team_id: int, public_ids: Collection[UUID]) -> dict[UUID, int]:
    """How many enabled rows of each alert no live HogFunction stands behind, by the alert's public id.

    These are the destinations a source that counts its HogFunctions misses. A row that copies a live
    HogFunction is that HogFunction's destination, by the rule delivery skips it with. Subscriber rows
    are left out, because a source counts its subscribers apart. One read for the whole page."""
    if not public_ids:
        return {}
    # The caller names the team, as `native_configuration_ids_by_source_config` takes it: a page of
    # embedded alerts is read where no team scope resolves.
    public_by_configuration = {
        configuration_id: legacy_id or configuration_id
        for configuration_id, legacy_id in PlatformAlertConfiguration.objects.unscoped()
        .filter(PlatformAlertConfiguration.with_destination_alert_ids(public_ids), team_id=team_id)
        .values_list("id", "legacy_configuration_id")
    }
    if not public_by_configuration:
        return {}
    rows = [
        row
        for row in AlertDestination.objects.unscoped().filter(
            team_id=team_id, configuration_id__in=list(public_by_configuration), enabled=True
        )
        if not _names_subscribers(row)
    ]
    copies = copies_of_live_hog_functions(
        team_id=team_id, copied_by_row={row.id: tuple(row.legacy_hog_function_ids or ()) for row in rows}
    )
    counts: dict[UUID, int] = {}
    for row in rows:
        if row.id not in copies:
            public_id = public_by_configuration[row.configuration_id]
            counts[public_id] = counts.get(public_id, 0) + 1
    return counts


def has_incident_destination(*, team_id: int, configuration_id: UUID) -> bool:
    """Whether the alert has an enabled incident manager, so that a firing that opens or closes needs a delivery."""
    return (
        AlertDestination.objects.for_team(team_id)
        .filter(configuration_id=configuration_id, type__in=INCIDENT_DESTINATION_TYPES, enabled=True)
        .exists()
    )


def hears_kind(
    *, team_id: int, configuration_id: UUID, destination_type: DestinationType, event_kind: AlertEventKind
) -> bool:
    """Whether an enabled destination of this type on the alert sends messages of this kind."""
    return (
        AlertDestination.objects.for_team(team_id)
        .filter(
            configuration_id=configuration_id,
            type=destination_type,
            enabled=True,
            event_kinds__contains=[event_kind.value],
        )
        .exists()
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
    """Replaces the alert's subscribers: one email and one in-app destination naming the same users,
    or none when nobody subscribes. False when the platform has no alert under this public id."""
    with transaction.atomic():
        configuration = (
            PlatformAlertConfiguration.objects.for_team(team_id)
            .select_for_update()
            .filter(PlatformAlertConfiguration.with_destination_alert_ids([public_id]))
            .first()
        )
        if configuration is None:
            return False
        stale = [row.id for row in _subscriber_rows(team_id, [configuration.id])]
        AlertDestination.objects.for_team(team_id).filter(id__in=stale).delete()
        users = sorted(set(user_ids))
        if users:
            kinds = [kind.value for kind in event_kinds]
            subscribers: list[AlertDestinationData] = [
                {"type": DestinationType.EMAIL, "email_user_ids": users},
                {
                    "type": DestinationType.IN_APP,
                    "in_app_user_ids": users,
                    "in_app_resource_type": in_app_resource_type,
                    "in_app_resource_id": in_app_resource_id,
                },
            ]
            AlertDestination.objects.for_team(team_id).bulk_create(
                AlertDestination(
                    team_id=team_id,
                    configuration=configuration,
                    type=data["type"],
                    config=dict(data),
                    event_kinds=kinds,
                )
                for data in subscribers
            )
    return True


def subscriber_user_ids_by_public_id(*, team_id: int, public_ids: Collection[UUID]) -> dict[UUID, tuple[int, ...]]:
    """The users each alert's subscriber destinations name. An alert with none is left out."""
    configurations = dict(
        PlatformAlertConfiguration.objects.for_team(team_id)
        .filter(PlatformAlertConfiguration.with_destination_alert_ids(public_ids))
        .values_list("id", "legacy_configuration_id")
    )
    return {
        configurations[row.configuration_id] or row.configuration_id: tuple(row.config["email_user_ids"])
        for row in _subscriber_rows(team_id, configurations)
        if row.type == DestinationType.EMAIL
    }


def enabled_configuration_ids_subscribed_by(*, team_ids: Collection[int], source_kind: str, user_id: int) -> list[UUID]:
    """The enabled configurations of a kind in these teams whose subscriber destinations name the user.

    Every enabled subscriber row of the teams' enabled configurations is read, because the config is
    encrypted and the database cannot filter on the users it names."""
    return [
        row.configuration_id
        for team_id in team_ids
        for row in AlertDestination.objects.for_team(team_id)
        .filter(
            configuration__source_kind=source_kind,
            configuration__enabled=True,
            type=DestinationType.EMAIL,
            enabled=True,
        )
        .only("configuration_id", "type", "config")
        .iterator(chunk_size=500)
        if user_id in row.config.get("email_user_ids", ())
    ]


def remove_subscriber(*, team_ids: Collection[int], user_id: int) -> int:
    """Takes a user out of every subscriber destination of these teams' alerts, and returns how many
    alerts named them. A destination left naming nobody is deleted.

    One alert per transaction, in id order, so this never holds two alerts' locks at once.
    """
    removed = 0
    for team_id in team_ids:
        rows = (
            AlertDestination.objects.for_team(team_id)
            .filter(type__in=[DestinationType.EMAIL, DestinationType.IN_APP])
            .only("configuration_id", "type", "config")
            .iterator(chunk_size=500)
        )
        naming = sorted({row.configuration_id for row in rows if user_id in _subscriber_user_ids(row)})
        for configuration_id in naming:
            with transaction.atomic():
                PlatformAlertConfiguration.objects.for_team(team_id).select_for_update().filter(
                    id=configuration_id
                ).first()
                for row in _subscriber_rows(team_id, [configuration_id]):
                    users = _subscriber_user_ids(row)
                    if user_id not in users:
                        continue
                    remaining = [named for named in users if named != user_id]
                    user_field, role_field = (
                        ("email_user_ids", "email_role_ids")
                        if row.type == DestinationType.EMAIL
                        else ("in_app_user_ids", "in_app_role_ids")
                    )
                    if not remaining and not row.config.get(role_field):
                        row.delete()
                        continue
                    if remaining:
                        row.config = {**row.config, user_field: remaining}
                    else:
                        row.config = {field: value for field, value in row.config.items() if field != user_field}
                    row.save(update_fields=["config", "updated_at"])
            removed += 1
    return removed


def _subscriber_user_ids(row: AlertDestination) -> list[int]:
    if row.type == DestinationType.EMAIL:
        return list(row.config.get("email_user_ids", []))
    return list(row.config.get("in_app_user_ids", []))


def _subscriber_rows(team_id: int, configuration_ids: Collection[UUID]) -> list[AlertDestination]:
    """Destinations that name users who subscribed, rather than a channel or addresses a person typed.

    Told apart in Python, because the config is encrypted and the database cannot read its keys.
    """
    rows = AlertDestination.objects.for_team(team_id).filter(
        configuration_id__in=list(configuration_ids), type__in=[DestinationType.EMAIL, DestinationType.IN_APP]
    )
    return [row for row in rows if _names_subscribers(row)]


def _names_subscribers(row: AlertDestination) -> bool:
    return row.type == DestinationType.IN_APP or (
        row.type == DestinationType.EMAIL and ("email_user_ids" in row.config or "email_role_ids" in row.config)
    )


def _refuse_incidents_the_source_never_sends(
    source_kind: str, alert_kind: str, destinations: Sequence[NewAlertDestination]
) -> None:
    # A source with no incident events never opens or resolves an incident, so an incident manager on
    # its alert would be saved and never hear anything.
    spec = source_configs.spec(SourceKind(source_kind), alert_kind)
    if spec is None or spec.incident_event_ids is not None:
        return
    for destination in destinations:
        if destination.data["type"] in INCIDENT_DESTINATION_TYPES:
            label = DestinationType(destination.data["type"]).label
            raise AlertDestinationValidationError(
                f"This alert can't open or resolve incidents, so it can't send to {label}. Choose another destination.",
                field="type",
            )


def _refuse_duplicates(
    team_id: int,
    configuration_id: UUID,
    destinations: Sequence[NewAlertDestination],
    hog_function_groups: Sequence[AlertDestinationGroup],
    except_id: UUID | None = None,
) -> None:
    """A second destination with the same address would send every message twice. `except_id` is the
    row being rewritten, which does not count as a second one. A row that copies one of the groups is
    checked through that group's live settings, since an edit to the HogFunctions leaves the row's stale."""
    groups = [group for group in hog_function_groups if group.hog_function_ids]
    grouped = {hog_function_id for group in groups for hog_function_id in group.hog_function_ids}
    seen = [
        _receiver(stored.data)
        for stored in list_alert_destinations(team_id=team_id, configuration_id=configuration_id)
        if stored.id != except_id and grouped.isdisjoint(stored.legacy_hog_function_ids)
    ]
    for destination in destinations:
        receiver = _receiver(destination.data)
        copied = set(destination.legacy_hog_function_ids)
        if receiver in seen or any(
            _receiver(group.data) == receiver and not copied.issuperset(group.hog_function_ids) for group in groups
        ):
            raise AlertDestinationValidationError("This alert already sends to this destination.", field="config")
        seen.append(receiver)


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
    """Adds the row for a destination its source has just written as `hog_function_ids`, so the
    destination outlives them. None when the platform has no alert under `public_id`. Delivery skips
    the row while any of these HogFunctions exists, so the destination sends once.

    With `only_while_platform_owned`, also None unless the platform evaluates the alert. The copy is
    locked for the check, the lock a handback takes before it changes the owner."""
    configurations = _configurations_by_public_id(team_id, public_id)
    if only_while_platform_owned:
        configurations = configurations.filter(owner=PlatformAlertOwner.PLATFORM).select_for_update()
    configuration_id = configurations.values_list("id", flat=True).first()
    if configuration_id is None:
        return None
    (created,) = create_alert_destinations(
        team_id=team_id,
        configuration_id=configuration_id,
        destinations=(
            NewAlertDestination(
                data=_own_fields(data),
                event_kinds=tuple(event_kinds),
                enabled=enabled,
                legacy_hog_function_ids=tuple(hog_function_ids),
                keeps_legacy_webhook_body=keeps_legacy_webhook_body,
            ),
        ),
        hog_function_groups=hog_function_groups,
    )
    return created


def list_source_destinations(
    *, team_id: int, public_id: UUID, hog_function_groups: Sequence[AlertDestinationGroup]
) -> tuple[SourceDestination, ...]:
    """The destinations a person sees on the page of an alert whose source keeps HogFunctions: each
    HogFunction group, with the row that copies it, then each row whose HogFunctions are gone.
    Subscriber rows are left out, because the source shows its subscribers apart."""
    groups = [group for group in hog_function_groups if group.hog_function_ids]
    rows = [
        _stored(row)
        for row in AlertDestination.objects.for_team(team_id)
        .filter(configuration__in=_configurations_by_public_id(team_id, public_id))
        .order_by("created_at", "id")
        if not _names_subscribers(row)
    ]
    row_by_hog_function_id = {
        hog_function_id: row for row in reversed(rows) for hog_function_id in row.legacy_hog_function_ids
    }
    matched: set[UUID] = set()
    listed: list[SourceDestination] = []
    for group in groups:
        row = next((row_by_hog_function_id[i] for i in group.hog_function_ids if i in row_by_hog_function_id), None)
        if row is not None:
            matched.add(row.id)
        listed.append(
            SourceDestination(
                destination_id=row.id if row is not None else None,
                hog_function_ids=group.hog_function_ids,
                data=_with_labels(group.data, row.data) if row is not None else group.data,
                enabled=group.fully_enabled,
            )
        )
    listed.extend(
        SourceDestination(
            destination_id=row.id,
            hog_function_ids=(),
            data=row.data,
            enabled=row.enabled,
            retired_hog_function_ids=row.legacy_hog_function_ids,
        )
        for row in rows
        if row.id not in matched
    )
    return tuple(listed)


def source_destinations_without_hog_functions(*, team_id: int, public_id: UUID) -> tuple[StoredAlertDestination, ...]:
    """The alert's rows that no live HogFunction stands behind, so they would send nothing once its source
    owns it again. Delivery's skip rule decides what counts as standing behind: any live HogFunction the
    row copies, disabled ones included. Subscriber rows are left out, because the source sends to its
    subscribers from its own record. Call it in a transaction: the rows stay locked until it ends, so a
    destination deleted meanwhile waits for the rebuild and then takes its new HogFunctions with it."""
    rows = [
        row
        for row in AlertDestination.objects.for_team(team_id)
        .filter(configuration__in=_configurations_by_public_id(team_id, public_id))
        .select_for_update(of=("self",))
        .order_by("created_at", "id")
        if not _names_subscribers(row)
    ]
    copies = copies_of_live_hog_functions(
        team_id=team_id, copied_by_row={row.id: row.legacy_hog_function_ids for row in rows}
    )
    return tuple(_stored(row) for row in rows if row.id not in copies)


def link_source_destination(*, team_id: int, destination_id: UUID, hog_function_ids: Collection[UUID]) -> None:
    """Makes the row copy these HogFunctions, so delivery skips it while they exist. The ids replace the
    old ones, which name HogFunctions that are gone. Raises `AlertDestinationValidationError` when the row is
    gone, because the HogFunctions would then send for a destination nobody has."""
    linked = (
        AlertDestination.objects.for_team(team_id)
        .filter(id=destination_id)
        .update(legacy_hog_function_ids=list(hog_function_ids))
    )
    if not linked:
        raise AlertDestinationValidationError("This destination was deleted.")


def delete_source_destination_rows(
    *, team_id: int, public_id: UUID, destination_ids: Collection[UUID], hog_function_ids: Collection[UUID]
) -> DeletedSourceDestinations:
    """Deletes the alert's rows named by id or that copy any of `hog_function_ids`. The HogFunctions it
    returns are only those copied by rows named by id: a delete by HogFunction ids keeps to the group it
    names, and a row that copies a group since split into two takes no other. Call it in a transaction."""
    if not destination_ids and not hog_function_ids:
        return DeletedSourceDestinations(row_types={}, copied_hog_function_ids=frozenset())
    rows = AlertDestination.objects.for_team(team_id).filter(
        models.Q(id__in=list(destination_ids)) | models.Q(legacy_hog_function_ids__overlap=list(hog_function_ids)),
        configuration__in=_configurations_by_public_id(team_id, public_id),
    )
    named = set(destination_ids)
    # Locked, so a delete that waits on a rollback's rebuild reads the HogFunctions it linked.
    found = list(rows.select_for_update(of=("self",)).values_list("id", "type", "legacy_hog_function_ids"))
    rows.delete()
    return DeletedSourceDestinations(
        row_types={row_id: row_type for row_id, row_type, _ in found},
        copied_hog_function_ids=frozenset(
            hog_function_id for row_id, _, copies in found if row_id in named for hog_function_id in copies
        ),
    )


def lock_source_configuration(*, team_id: int, public_id: UUID) -> None:
    """Locks the alert's platform copy, in the caller's transaction. A move between a row and HogFunctions
    takes this lock before the HogFunctions', in the same order as a delete of the alert, so the two
    cannot deadlock."""
    list(_configurations_by_public_id(team_id, public_id).select_for_update().values_list("id", flat=True))


def has_firing_instance(*, team_id: int, public_id: UUID) -> bool:
    """Whether any instance of the alert is inside a firing, whatever its last check said. An errored or
    broken check leaves the firing, and the incident it opened, in place."""
    return (
        PlatformAlert.objects.for_team(team_id)
        .filter(configuration__in=_configurations_by_public_id(team_id, public_id), state=PlatformAlertState.FIRING)
        .exists()
    )


def lock_source_destination_row(
    *, team_id: int, public_id: UUID, destination_id: UUID
) -> StoredAlertDestination | None:
    """One of the alert's rows, locked until the caller's transaction ends, so a delete waits for the
    HogFunctions the caller links to it. None for an id that is not the alert's."""
    row = (
        AlertDestination.objects.for_team(team_id)
        .select_for_update()
        .filter(id=destination_id, configuration__in=_configurations_by_public_id(team_id, public_id))
        .first()
    )
    return _stored(row) if row is not None else None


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
    """Makes the row that copied a destination's HogFunctions, which the caller has just retired, send the
    standard message instead, in the caller's transaction. A destination with no such row gets a new one.

    The row keeps its id, which Terraform and the pages hold, and from now on copies none of the
    HogFunctions: a HogFunction saved as deleted later deletes every row that copies it. Any other row
    that copied them goes, because one row stands for the destination. Refused unless the platform
    evaluates the alert, since only the platform sends rows."""
    configuration_id = (
        _configurations_by_public_id(team_id, public_id)
        .filter(owner=PlatformAlertOwner.PLATFORM)
        .values_list("id", flat=True)
        .first()
    )
    if configuration_id is None:
        raise AlertDestinationValidationError(
            "PostHog alerts doesn't check this alert yet, so it can't send the standard message.", field="type"
        )
    retired = set(retired_hog_function_ids)
    others = [group for group in hog_function_groups if retired.isdisjoint(group.hog_function_ids)]
    restored = NewAlertDestination(data=_own_fields(data), event_kinds=tuple(event_kinds), enabled=enabled)
    kept = (
        AlertDestination.objects.for_team(team_id)
        .filter(configuration_id=configuration_id, legacy_hog_function_ids__overlap=list(retired))
        .select_for_update()
        .order_by("created_at", "id")
        .first()
    )
    if kept is None:
        delete_rows_copying(team_id=team_id, hog_function_ids=retired)
        (created,) = create_alert_destinations(
            team_id=team_id, configuration_id=configuration_id, destinations=(restored,), hog_function_groups=others
        )
        return created
    AlertDestination.objects.for_team(team_id).filter(legacy_hog_function_ids__overlap=list(retired)).exclude(
        id=kept.id
    ).delete()
    _validate(restored)
    _refuse_duplicates(team_id, configuration_id, (restored,), others, except_id=kept.id)
    kept.type = restored.data["type"]
    kept.config = dict(restored.data)
    kept.event_kinds = [kind.value for kind in restored.event_kinds]
    # nosemgrep: platform-alert-state-direct-mutation (a destination row's own switch, not an alert's lifecycle)
    kept.enabled = restored.enabled
    kept.legacy_hog_function_ids = []
    kept.keeps_legacy_webhook_body = False
    # nosemgrep: platform-alert-state-direct-mutation (a destination row's own switch, not an alert's lifecycle)
    kept.consecutive_failures = 0
    kept.disabled_reason = None
    kept.save()
    return _stored(kept)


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
    """Rewrites the one row that copies `hog_function_ids` from their live settings, in the caller's
    transaction, keeping the row's id, which Terraform and API callers hold. The row goes on copying
    exactly these HogFunctions. None when no row or more than one row copies them, so the caller decides
    which row stands for the destination. Raises `AlertDestinationValidationError` when the alert already
    sends there through another destination."""
    configuration_id = (
        _configurations_by_public_id(team_id, public_id).select_for_update().values_list("id", flat=True).first()
    )
    if configuration_id is None:
        return None
    rows = list(
        AlertDestination.objects.for_team(team_id)
        .filter(configuration_id=configuration_id, legacy_hog_function_ids__overlap=list(hog_function_ids))
        .select_for_update()
        .order_by("created_at", "id")[:2]
    )
    if len(rows) != 1:
        return None
    (kept,) = rows
    refreshed = NewAlertDestination(
        data=_own_fields(data),
        event_kinds=tuple(event_kinds),
        enabled=enabled,
        legacy_hog_function_ids=tuple(hog_function_ids),
        keeps_legacy_webhook_body=keeps_legacy_webhook_body,
    )
    _validate(refreshed)
    _refuse_duplicates(team_id, configuration_id, (refreshed,), hog_function_groups, except_id=kept.id)
    kept.type = refreshed.data["type"]
    kept.config = dict(refreshed.data)
    kept.event_kinds = [kind.value for kind in refreshed.event_kinds]
    # nosemgrep: platform-alert-state-direct-mutation (a destination row's own switch, not an alert's lifecycle)
    kept.enabled = refreshed.enabled
    kept.legacy_hog_function_ids = list(refreshed.legacy_hog_function_ids)
    kept.keeps_legacy_webhook_body = refreshed.keeps_legacy_webhook_body
    # nosemgrep: platform-alert-state-direct-mutation (a destination row's own switch, not an alert's lifecycle)
    kept.consecutive_failures = 0
    kept.disabled_reason = None
    kept.save()
    return _stored(kept)


def delete_rows_copying(*, team_id: int, hog_function_ids: Collection[UUID]) -> int:
    """Deletes every row that copies one of these HogFunctions, for HogFunctions deleted outside the alert's
    own routes. Without it the row would stop being skipped and keep sending to the deleted destination."""
    if not hog_function_ids:
        return 0
    deleted, _ = (
        AlertDestination.objects.for_team(team_id)
        .filter(legacy_hog_function_ids__overlap=list(hog_function_ids))
        .delete()
    )
    return deleted


def copied_by_source_rows(*, team_id: int, public_id: UUID, hog_function_ids: Collection[UUID]) -> frozenset[UUID]:
    """The ids among `hog_function_ids` that one of the alert's rows copies, whether or not the HogFunctions
    still exist."""
    if not hog_function_ids:
        return frozenset()
    wanted = set(hog_function_ids)
    copies = (
        AlertDestination.objects.for_team(team_id)
        .filter(
            configuration__in=_configurations_by_public_id(team_id, public_id),
            legacy_hog_function_ids__overlap=list(wanted),
        )
        .values_list("legacy_hog_function_ids", flat=True)
    )
    return frozenset(
        hog_function_id for row_copies in copies for hog_function_id in row_copies if hog_function_id in wanted
    )


# The fields each type sends with. A field of another type, such as a PagerDuty default on a Slack
# request, would be stored and then shown unredacted, because redaction reads the type's own fields.
_FIELDS_BY_TYPE: Final[dict[DestinationType, tuple[str, ...]]] = {
    DestinationType.SLACK: ("slack_workspace_id", "slack_channel_id", "slack_channel_name"),
    DestinationType.WEBHOOK: ("webhook_url", "webhook_headers"),
    DestinationType.TEAMS: ("webhook_url",),
    DestinationType.DISCORD: ("webhook_url",),
    DestinationType.PAGERDUTY: ("pagerduty_routing_key", "pagerduty_severity", "pagerduty_region"),
}


def _own_fields(data: AlertDestinationData) -> AlertDestinationData:
    fields = _FIELDS_BY_TYPE.get(DestinationType(data["type"]))
    if fields is None:
        return data
    own = cast(AlertDestinationData, {key: value for key, value in data.items() if key in fields})
    own["type"] = data["type"]
    return own


def _configurations_by_public_id(team_id: int, public_id: UUID) -> models.QuerySet[PlatformAlertConfiguration]:
    return PlatformAlertConfiguration.objects.for_team(team_id).filter(
        PlatformAlertConfiguration.with_destination_alert_ids([public_id])
    )


def _with_labels(live: AlertDestinationData, copy: AlertDestinationData) -> AlertDestinationData:
    """The HogFunctions' live settings, with the labels the row keeps and they do not, such as a Slack
    channel's name. A HogFunction edited since the copy keeps none, because the label may be stale."""
    if _receiver(live) != _receiver(copy):
        return live
    return cast(AlertDestinationData, {**copy, **live})


def _receiver(data: AlertDestinationData) -> dict[str, object]:
    """What decides where and how a destination sends, without the fields that only label it."""
    return {key: value for key, value in data.items() if key not in _DISPLAY_ONLY_FIELDS}


def _validate(destination: NewAlertDestination) -> None:
    validate_destination_data(destination.data)
    validate_event_kinds(destination.event_kinds)


def validate_destination_data(data: AlertDestinationData) -> None:
    """Where and how a destination sends. A team-wide receiver shares these rules with an alert's own destination."""
    destination_type = data.get("type")
    if destination_type not in DestinationType.values:
        raise AlertDestinationValidationError("This destination type is not supported.", field="type")
    fields = _REQUIRED_FIELDS[DestinationType(destination_type)]
    if destination_type == DestinationType.EMAIL and (data.get("email_user_ids") or data.get("email_role_ids")):
        fields = tuple(field for field in ("email_user_ids", "email_role_ids") if field in data)
    if destination_type == DestinationType.IN_APP:
        if not (data.get("in_app_user_ids") or data.get("in_app_role_ids")):
            raise AlertDestinationValidationError(
                "Choose at least one project member or organization role.", field="config"
            )
        fields = tuple(field for field in ("in_app_user_ids", "in_app_role_ids") if field in data)
    elif missing := [key for key in fields if not data.get(key)]:
        raise AlertDestinationValidationError(f"This destination needs {', '.join(missing)}.", field="config")
    malformed = [key for key in fields if not _FIELD_CHECKS[key](data.get(key))]
    if malformed:
        raise AlertDestinationValidationError(
            f"This destination has an invalid {', '.join(malformed)}.", field="config"
        )
    refusal = refused_destination(data)
    if refusal is not None:
        raise AlertDestinationValidationError(refusal, field="config")


def validate_event_kinds(event_kinds: Collection[AlertEventKind]) -> None:
    if not event_kinds:
        raise AlertDestinationValidationError("Choose at least one event to send.", field="event_kinds")
    if not set(event_kinds) <= DESTINATION_EVENT_KINDS:
        raise AlertDestinationValidationError("A destination cannot send about this event.", field="event_kinds")


def redact_destination_data(data: AlertDestinationData) -> AlertDestinationData:
    """Drop the parts of a destination's configuration that are a credential."""
    redacted = cast(AlertDestinationData, {key: value for key, value in data.items() if key != "webhook_headers"})
    if (webhook_url := data.get("webhook_url")) is not None:
        redacted["webhook_url"] = _redact_url(webhook_url)
    # Keep the tail a person needs to tell two credentials apart.
    if (routing_key := data.get("pagerduty_routing_key")) is not None:
        redacted["pagerduty_routing_key"] = _tail(routing_key)
    if (secret := data.get("incident_io_secret")) is not None:
        redacted["incident_io_secret"] = _tail(secret)
    return redacted


def _tail(credential: str) -> str:
    return f"••••{credential[-4:]}"


def _redact_url(value: str) -> str:
    """Keep only the parts a person needs to tell two destinations apart. The path,
    query and userinfo carry the channel secret for every webhook-style provider."""
    try:
        # The sender's URL parser reads a backslash as a slash, so a path hidden behind one is still a path.
        parsed = urlsplit(value.replace("\\", "/"))
        scheme, hostname, port = parsed.scheme, parsed.hostname, parsed.port
    except ValueError:
        return "<redacted>"
    if not scheme or not hostname:
        return "<redacted>"
    authority = f"{hostname}:{port}" if port is not None else hostname
    return f"{scheme}://{authority}"


def _stored(row: AlertDestination) -> StoredAlertDestination:
    return StoredAlertDestination(
        id=row.id,
        configuration_id=row.configuration_id,
        data=cast(AlertDestinationData, row.config),
        event_kinds=tuple(AlertEventKind(kind) for kind in row.event_kinds),
        enabled=row.enabled,
        consecutive_failures=row.consecutive_failures,
        legacy_hog_function_ids=tuple(row.legacy_hog_function_ids),
        keeps_legacy_webhook_body=row.keeps_legacy_webhook_body,
    )
