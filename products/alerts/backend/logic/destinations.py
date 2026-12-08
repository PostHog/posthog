"""Django persistence and dispatch for alert notification destinations."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple, cast
from uuid import UUID

from django.db import transaction
from django.db.models import BooleanField, F, Func, JSONField, Q, QuerySet, Value

import structlog
import posthoganalytics
from prometheus_client import Counter
from rest_framework.exceptions import ValidationError as DRFValidationError

from posthog.exceptions_capture import capture_exception
from posthog.kafka_client.client import ProduceResult
from posthog.plugins.plugin_server_api import reload_hog_functions_on_workers

from products.alerts.backend.facade.contracts import AlertInternalEvent, AlertInternalEventsNotDelivered
from products.alerts.backend.logic.destination_configs import SPEC_BY_TEMPLATE_ID, _WebhookUrlDestination, url_hostname
from products.alerts.backend.logic.insight_alert_destinations import with_secret_inputs
from products.alerts_platform.backend.facade.contracts import (
    ActiveAlertDestination,
    AlertDestinationConfig,
    AlertDestinationData,
    AlertDestinationGroup,
    AlertDestinationValidationError,
    OwnedAlertDestination,
)
from products.cdp.backend.facade.api import create_hog_functions
from products.cdp.backend.facade.models import HogFunction, HogFunctionType
from products.cdp.backend.internal_events import (
    InternalEventEvent,
    flush_internal_events_producer,
    produce_internal_event,
)

logger = structlog.get_logger(__name__)

ALERT_INTERNAL_EVENT_DELIVERY_FAILURES = Counter(
    "posthog_alert_internal_event_delivery_failures_total",
    "Number of alert internal events that failed delivery",
    labelnames=["event_name"],
)


class AlertDestinationGroupKey(NamedTuple):
    template_id: str
    config: tuple[tuple[str, Any], ...] | None

    @property
    def is_config_readable(self) -> bool:
        return self.config is not None


class AlertDestinationRow(NamedTuple):
    hog_function_id: UUID
    template_id: str | None
    inputs: dict[str, Any] | None


def stored_inputs(inputs: dict[str, Any] | None, encrypted_inputs: dict[str, Any] | None) -> dict[str, Any]:
    """The inputs a destination was built with. A HogFunction keeps its secret inputs in a
    separate encrypted column, and a read that tells destinations apart needs them back."""
    return {**(inputs or {}), **(encrypted_inputs or {})}


def alert_destination_group_key(*, template_id: str, inputs: dict[str, Any] | None) -> AlertDestinationGroupKey:
    spec = SPEC_BY_TEMPLATE_ID.get(template_id)
    if spec is None:
        return AlertDestinationGroupKey(template_id, None)
    data = spec.read(inputs or {})
    config = {key: _hashable(value) for key, value in data.items() if key != "type"}
    return AlertDestinationGroupKey(template_id, tuple(sorted(config.items())) if config else None)


class _FrozenMapping(tuple):
    """A dict value, such as added webhook headers, held as sorted pairs so a group key stays hashable."""


def _hashable(value: Any) -> Any:
    return _FrozenMapping(sorted(value.items())) if isinstance(value, dict) else value


def _thawed(value: Any) -> Any:
    return dict(value) if isinstance(value, _FrozenMapping) else value


def group_alert_destination_rows(rows: Collection[AlertDestinationRow]) -> dict[AlertDestinationGroupKey, set[UUID]]:
    keys_by_row = [
        (row.hog_function_id, alert_destination_group_key(template_id=row.template_id or "", inputs=row.inputs))
        for row in rows
    ]
    templates_with_an_unreadable_row = {key.template_id for _, key in keys_by_row if not key.is_config_readable}

    ids_by_group: dict[AlertDestinationGroupKey, set[UUID]] = {}
    for hog_function_id, key in keys_by_row:
        widened_key = (
            AlertDestinationGroupKey(key.template_id, None)
            if key.template_id in templates_with_an_unreadable_row
            else key
        )
        ids_by_group.setdefault(widened_key, set()).add(hog_function_id)
    return ids_by_group


# Only these receive alert events. Any other function on the same event id reads captured events.
RECEIVES_ALERT_EVENTS: Final = {"type": "internal_destination", "filters__source": "internal-events"}


def list_alert_destination_groups(
    *, team_id: int, alert_id: str, allowed_event_ids: Collection[str], receives_alert_events_only: bool = False
) -> list[AlertDestinationGroup]:
    functions = owned_alert_destinations_qs(team_id=team_id, alert_ids=[alert_id], allowed_event_ids=allowed_event_ids)
    if receives_alert_events_only:
        functions = functions.filter(**RECEIVES_ALERT_EVENTS)
    raw_rows = list(
        functions.order_by("created_at", "id").values_list("id", "template_id", "inputs", "encrypted_inputs", "enabled")
    )
    rows = [
        AlertDestinationRow(row_id, template_id, stored_inputs(inputs, encrypted_inputs))
        for row_id, template_id, inputs, encrypted_inputs, _ in raw_rows
    ]
    grouped_ids = group_alert_destination_rows(rows)
    enabled_by_id = {row_id: enabled for row_id, _, _, _, enabled in raw_rows}

    groups: list[AlertDestinationGroup] = []
    for key, ids in grouped_ids.items():
        spec = SPEC_BY_TEMPLATE_ID.get(key.template_id)
        if spec is None:
            continue
        data = cast(
            AlertDestinationData, {"type": spec.type, **{name: _thawed(value) for name, value in key.config or ()}}
        )
        groups.append(
            AlertDestinationGroup(
                hog_function_ids=tuple(sorted(ids)),
                data=data,
                fully_enabled=all(enabled_by_id[hog_function_id] for hog_function_id in ids),
            )
        )
    return groups


def owned_alert_destinations_qs(
    *,
    team_id: int,
    alert_ids: Collection[str],
    allowed_event_ids: Collection[str],
    known_templates_only: bool = True,
) -> QuerySet[HogFunction]:
    alert_id_filter = Q(pk__in=[])
    for alert_id in alert_ids:
        alert_id_filter |= Q(filters__properties__contains=[{"key": "alert_id", "value": alert_id}])
    functions = HogFunction.objects.filter(
        alert_id_filter,
        _allowed_event_filter(allowed_event_ids),
        team_id=team_id,
        deleted=False,
    )
    return functions.filter(template_id__in=SPEC_BY_TEMPLATE_ID) if known_templates_only else functions


def live_hog_function_ids(*, team_id: int, hog_function_ids: Collection[UUID]) -> frozenset[UUID]:
    """The named HogFunctions that are not deleted, whatever their filters say."""
    return frozenset(
        HogFunction.objects.filter(team_id=team_id, id__in=list(hog_function_ids), deleted=False).values_list(
            "id", flat=True
        )
    )


def terraform_read_hog_function_ids(*, team_id: int, hog_function_ids: Collection[UUID]) -> frozenset[UUID]:
    """The HogFunctions that a Terraform state has read at least once, so a state may still manage them."""
    return frozenset(
        HogFunction.objects.filter(
            team_id=team_id, id__in=list(hog_function_ids), last_terraform_read_at__isnull=False
        ).values_list("id", flat=True)
    )


def owned_alert_destination_ids(
    *, team_id: int, alert_id: str, allowed_event_ids: Collection[str], hog_function_ids: Collection[UUID]
) -> frozenset[UUID]:
    """The named HogFunctions that are destinations of this alert, without reading their inputs."""
    return frozenset(
        owned_alert_destinations_qs(team_id=team_id, alert_ids=[alert_id], allowed_event_ids=allowed_event_ids)
        .filter(pk__in=list(hog_function_ids))
        .values_list("id", flat=True)
    )


def lock_alert_destinations(*, team_id: int, alert_id: str, allowed_event_ids: Collection[str]) -> None:
    """Locks the alert's HogFunction destinations until the caller's transaction ends, so an edit
    through the HogFunction API waits instead of landing between a read and a write."""
    list(
        owned_alert_destinations_qs(
            team_id=team_id, alert_ids=[alert_id], allowed_event_ids=allowed_event_ids, known_templates_only=False
        )
        .select_for_update()
        .values_list("id", flat=True)
    )


def list_owned_alert_destinations(
    *,
    team_id: int,
    alert_ids: Collection[str],
    allowed_event_ids: Collection[str],
    template_ids: Collection[str],
    enabled: bool,
) -> tuple[OwnedAlertDestination, ...]:
    """Alert-owned destination rows, without their stored inputs.

    `inputs` is several KB per row and is what a caller listing many alerts must not pay
    for, so this read stops at the columns a caller needs to tell one destination from
    another.
    """
    queryset = owned_alert_destinations_qs(
        team_id=team_id, alert_ids=alert_ids, allowed_event_ids=allowed_event_ids
    ).filter(template_id__in=list(template_ids), enabled=enabled)
    return tuple(
        OwnedAlertDestination(
            hog_function_id=hog_function_id,
            template_id=template_id,
            filters=filters if isinstance(filters, dict) else None,
        )
        for hog_function_id, template_id, filters in queryset.values_list("id", "template_id", "filters")
    )


def configured_destination_template_ids(
    *, team_id: int, alert_id: str, allowed_event_ids: Collection[str]
) -> frozenset[str]:
    """The distinct HogFunction templates one alert has a destination for.

    One indexed column with DISTINCT, because a list serializer runs this once per alert and
    reading whole rows would pull their stored inputs, several KB each.
    """
    template_ids = (
        owned_alert_destinations_qs(team_id=team_id, alert_ids=[alert_id], allowed_event_ids=allowed_event_ids)
        .values_list("template_id", flat=True)
        .distinct()
    )
    # The queryset filters template_id__in, so no row it returns has a null template.
    return frozenset(cast(Collection[str], template_ids))


# An `alert_id` condition on event properties. A person or group condition reads other
# properties, so it neither binds nor excludes the alert. A missing or null type is an event
# filter, and a missing or null operator is `exact`, as the consumer reads them.
_EVENT_ALERT_ID = '@.key == "alert_id" && (!(exists(@.type)) || @.type == null || @.type == "event")'
_EXACT_OPERATOR = '(!(exists(@.operator)) || @.operator == null || @.operator == "exact")'
# The consumer compares a list value by membership, and treats an empty list as no filter.
_VALUE_IS_AN_ID = '(@.value.type() == "string" || (@.value.type() == "array" && exists(@.value[*])))'
_VALUE_MATCHES_THIS_ALERT = (
    '((@.value.type() == "string" && @.value == $alert_id)'
    ' || (@.value.type() == "array" && exists(@.value[*] ? (@ == $alert_id))))'
)
# Only a single string id binds a function to one alert.
_BOUND_TO_THIS_ALERT_PATH = (
    f'$.properties[*] ? ({_EVENT_ALERT_ID} && {_EXACT_OPERATOR} && @.value.type() == "string" && @.value == $alert_id)'
)
# The consumer ANDs every property filter, so a second alert_id condition that this alert fails
# (exact on other ids, or `is_not` this one) means the function never runs for it. Conditions
# this alert passes, such as `is_not` another id, are kept.
_EXCLUDES_THIS_ALERT_PATH = (
    f"$.properties[*] ? ({_EVENT_ALERT_ID} && (({_EXACT_OPERATOR} && {_VALUE_IS_AN_ID}"
    f' && !{_VALUE_MATCHES_THIS_ALERT}) || (@.operator == "is_not" && {_VALUE_MATCHES_THIS_ALERT})))'
)


def _alert_id_path_exists(path: str, alert_id: str) -> Func:
    return Func(
        F("filters"),
        Value(path),
        Value({"alert_id": alert_id}, output_field=JSONField()),
        function="jsonb_path_exists",
        output_field=BooleanField(),
    )


def _active_alert_destinations_qs(
    *, team_id: int, alert_id: str, allowed_event_ids: Collection[str]
) -> QuerySet[HogFunction]:
    return (
        owned_alert_destinations_qs(
            team_id=team_id, alert_ids=[alert_id], allowed_event_ids=allowed_event_ids, known_templates_only=False
        )
        .annotate(
            bound_to_this_alert=_alert_id_path_exists(_BOUND_TO_THIS_ALERT_PATH, alert_id),
            excludes_this_alert=_alert_id_path_exists(_EXCLUDES_THIS_ALERT_PATH, alert_id),
        )
        .filter(
            bound_to_this_alert=True,
            excludes_this_alert=False,
            type="internal_destination",
            filters__source="internal-events",
            enabled=True,
        )
    )


def _raise_if_alert_already_has_these_destination_configs(
    *,
    team_id: int,
    alert_id: str,
    allowed_event_ids: Collection[str],
    configs: Collection[AlertDestinationConfig],
) -> None:
    wanted_keys = {
        alert_destination_group_key(template_id=config.payload["template_id"], inputs=config.payload["inputs"])
        for config in configs
    }
    # An unreadable config can't be compared, so it can't be proven a duplicate.
    readable_keys = {key for key in wanted_keys if key.is_config_readable}
    if not readable_keys:
        return
    stored_rows = (
        owned_alert_destinations_qs(team_id=team_id, alert_ids=[alert_id], allowed_event_ids=allowed_event_ids)
        .filter(template_id__in={key.template_id for key in readable_keys})
        .values_list("template_id", "inputs", "encrypted_inputs")
    )
    if any(
        alert_destination_group_key(template_id=template_id or "", inputs=stored_inputs(inputs, encrypted_inputs))
        in readable_keys
        for template_id, inputs, encrypted_inputs in stored_rows
    ):
        raise AlertDestinationValidationError("This destination is already configured for this alert.")


def create_alert_destination_hog_functions(
    configs: list[AlertDestinationConfig],
    *,
    team_id: int,
    created_by_id: int | None,
    alert_id: str,
    allowed_event_ids: Collection[str],
) -> tuple[UUID, ...]:
    """Persist one HogFunction per config and return their ids.

    Every config belongs to `team_id`; the caller builds them for one alert at a time.
    """
    if not configs:
        return ()
    with transaction.atomic():
        _raise_if_alert_already_has_these_destination_configs(
            team_id=team_id,
            alert_id=alert_id,
            allowed_event_ids=allowed_event_ids,
            configs=configs,
        )
        created_ids = create_hog_functions(
            [_with_secret_url(config.payload) for config in configs],
            team_id=team_id,
            created_by_id=created_by_id,
            allow_managed_alert_destination=True,
        )
        _reload_hog_functions_after_commit(team_id=team_id, hog_function_ids=created_ids)
    return tuple(created_ids)


def rebuild_source_destination_hog_functions(
    *,
    team_id: int,
    alert_id: UUID,
    created_by_id: int | None,
    allowed_event_ids: Collection[str],
    build_configs: Callable[[AlertDestinationData], Sequence[AlertDestinationConfig]],
) -> tuple[UUID, ...]:
    """Gives every `AlertDestination` row of the alert that no live HogFunction stands behind the
    HogFunctions its source's route would create for it, and links the row to them. Returns the rows
    rebuilt. Call it in the caller's transaction, because a refused row raises
    `AlertDestinationValidationError` after earlier rows were written."""
    # The platform facade pulls the query stack, and `AppConfig.ready()` loads this module.
    from products.alerts_platform.backend.facade.api import (  # noqa: PLC0415
        link_source_destination,
        source_destinations_without_hog_functions,
    )

    rebuilt: list[UUID] = []
    for destination in source_destinations_without_hog_functions(team_id=team_id, public_id=alert_id):
        # A row delivery disabled stays off on the source too, rather than sending again after the handback.
        configs = [
            AlertDestinationConfig(payload={**config.payload, "enabled": destination.enabled})
            for config in build_configs(destination.data)
        ]
        try:
            hog_function_ids = create_alert_destination_hog_functions(
                configs,
                team_id=team_id,
                created_by_id=created_by_id,
                alert_id=str(alert_id),
                allowed_event_ids=allowed_event_ids,
            )
        except DRFValidationError as error:
            raise AlertDestinationValidationError(str(error.detail)) from error
        link_source_destination(team_id=team_id, destination_id=destination.id, hog_function_ids=hog_function_ids)
        rebuilt.append(destination.id)
    return tuple(rebuilt)


def _with_secret_url(payload: dict[str, Any]) -> dict[str, Any]:
    """The row keeps a URL destination's address encrypted, and the URL is the channel's credential.
    Marking it secret stores it in `encrypted_inputs` and masks it in the HogFunction API, as the insight
    URL route does. A builder that already sets a schema keeps it."""
    spec = SPEC_BY_TEMPLATE_ID.get(payload.get("template_id", ""))
    if not isinstance(spec, _WebhookUrlDestination) or "inputs_schema" in payload:
        return payload
    return {**payload, "inputs_schema": with_secret_inputs(spec.template_id, spec.address_input_keys)}


def _report_unreadable_destination_configs(
    *, team_id: int, alert_id: str, rows: Collection[AlertDestinationRow]
) -> None:
    row_counts_by_template: dict[str, int] = {}
    for row in rows:
        template_id = row.template_id or ""
        if not alert_destination_group_key(template_id=template_id, inputs=row.inputs).is_config_readable:
            row_counts_by_template[template_id] = row_counts_by_template.get(template_id, 0) + 1
    for template_id, count in row_counts_by_template.items():
        posthoganalytics.capture(
            distinct_id=f"team_{team_id}",
            event="alert destination config unreadable",
            properties={
                "alert_id": alert_id,
                "feature": "alerts",
                "row_count": count,
                "team_id": team_id,
                "template_id": template_id,
            },
        )
    if row_counts_by_template:
        logger.warning(
            "Alert destination config could not be read",
            alert_id=alert_id,
            feature="alerts",
            row_counts_by_template=row_counts_by_template,
            team_id=team_id,
        )


def soft_delete_alert_destinations(
    *,
    team_id: int,
    alert_id: str,
    allowed_event_ids: Collection[str],
    hog_function_ids: list[UUID],
) -> dict[UUID, str | None]:
    """Soft-deletes the alert's destinations among `hog_function_ids`, and returns each one's
    destination type, None for a template no destination type matches."""
    unique_ids = set(hog_function_ids)
    with transaction.atomic():
        owned_rows = [
            AlertDestinationRow(row_id, template_id, stored_inputs(inputs, encrypted_inputs))
            for row_id, template_id, inputs, encrypted_inputs in owned_alert_destinations_qs(
                team_id=team_id, alert_ids=[alert_id], allowed_event_ids=allowed_event_ids
            )
            .select_for_update()
            .values_list("id", "template_id", "inputs", "encrypted_inputs")
        ]
        owned_ids = {row.hog_function_id for row in owned_rows}
        invalid_ids = unique_ids - owned_ids
        if invalid_ids:
            formatted_ids = ", ".join(str(hog_function_id) for hog_function_id in sorted(invalid_ids, key=str))
            raise AlertDestinationValidationError(
                f"These HogFunctions do not belong to this alert: {formatted_ids}. Refresh the alert and try again.",
                field="hog_function_ids",
            )

        _report_unreadable_destination_configs(team_id=team_id, alert_id=alert_id, rows=owned_rows)

        for group_key, group_ids in group_alert_destination_rows(owned_rows).items():
            names_only_part_of_the_group = bool(group_ids & unique_ids) and not group_ids <= unique_ids
            if names_only_part_of_the_group:
                message = (
                    "Delete all destinations in this group together."
                    if group_key.is_config_readable
                    else "Some destinations of this type have settings that can no longer be read. To delete any of them, remove every destination of this type together."
                )
                raise AlertDestinationValidationError(message, field="hog_function_ids")

        HogFunction.objects.filter(team_id=team_id, id__in=unique_ids).update(deleted=True, enabled=False)
        _reload_hog_functions_after_commit(team_id=team_id, hog_function_ids=unique_ids)
    return {
        row.hog_function_id: spec.type.value
        if row.template_id and (spec := SPEC_BY_TEMPLATE_ID.get(row.template_id))
        else None
        for row in owned_rows
        if row.hog_function_id in unique_ids
    }


def retire_alert_hog_functions(*, team_id: int, alert_id: str) -> None:
    """Switches off and soft-deletes every HogFunction destination of a deleted alert, whatever its events."""
    for hog_function in HogFunction.objects.filter(
        team_id=team_id,
        type=HogFunctionType.INTERNAL_DESTINATION,
        deleted=False,
        filters__contains={"properties": [{"key": "alert_id", "value": alert_id}]},
    ):
        # nosemgrep: insight-alert-state-direct-mutation (writes HogFunction.enabled, not the alert's state)
        hog_function.enabled = False
        hog_function.deleted = True
        hog_function.save()


def retire_linked_hog_functions(*, team_id: int, alert_id: UUID, hog_function_ids: Collection[UUID]) -> None:
    """Switches off and soft-deletes the named HogFunctions of one alert, whatever their events. One
    that filters on another alert is left alone, so a row cannot retire a function it does not send for."""
    retired = set(
        HogFunction.objects.filter(
            team_id=team_id,
            id__in=list(hog_function_ids),
            type=HogFunctionType.INTERNAL_DESTINATION,
            deleted=False,
            filters__properties__contains=[{"key": "alert_id", "value": str(alert_id)}],
        )
        .select_for_update()
        .values_list("id", flat=True)
    )
    HogFunction.objects.filter(team_id=team_id, id__in=retired).update(deleted=True, enabled=False)
    _reload_hog_functions_after_commit(team_id=team_id, hog_function_ids=retired)


def soft_delete_all_alert_destinations(*, team_id: int, alert_id: str, allowed_event_ids: Collection[str]) -> int:
    return soft_delete_alert_destinations_for_alerts(
        team_id=team_id, alert_ids=[alert_id], allowed_event_ids=allowed_event_ids
    )


def soft_delete_alert_destinations_for_alerts(
    *, team_id: int, alert_ids: Collection[str], allowed_event_ids: Collection[str]
) -> int:
    """Soft-delete alert-owned destinations in bulk."""
    with transaction.atomic():
        destination_ids = set(
            owned_alert_destinations_qs(team_id=team_id, alert_ids=alert_ids, allowed_event_ids=allowed_event_ids)
            .select_for_update()
            .values_list("id", flat=True)
        )
        deleted_count = HogFunction.objects.filter(team_id=team_id, id__in=destination_ids).update(
            deleted=True, enabled=False
        )
        _reload_hog_functions_after_commit(team_id=team_id, hog_function_ids=destination_ids)
        return deleted_count


def count_active_alert_destinations(*, team_id: int, alert_id: str, allowed_event_ids: Collection[str]) -> int:
    return _active_alert_destinations_qs(
        team_id=team_id, alert_id=alert_id, allowed_event_ids=allowed_event_ids
    ).count()


def active_alert_destination_counts(
    *, team_id: int, alert_ids: Collection[str], allowed_event_ids: Collection[str]
) -> dict[str, int]:
    """`count_active_alert_destinations` for a page of alerts, in one read of the functions' filters."""
    counts: dict[str, int] = {}
    functions = (
        owned_alert_destinations_qs(
            team_id=team_id, alert_ids=alert_ids, allowed_event_ids=allowed_event_ids, known_templates_only=False
        )
        .filter(type="internal_destination", filters__source="internal-events", enabled=True)
        .values_list("filters", flat=True)
    )
    for filters in functions:
        bound = _bound_alert_id(filters)
        if bound is not None and bound in alert_ids:
            counts[bound] = counts.get(bound, 0) + 1
    return counts


def _bound_alert_id(filters: Any) -> str | None:
    """The one alert a function's event filters bind it to, read as `_BOUND_TO_THIS_ALERT_PATH` and
    `_EXCLUDES_THIS_ALERT_PATH` do: one exact string id, which no other condition rules out."""
    properties = filters.get("properties") if isinstance(filters, dict) else None
    exact: set[str] = set()
    within: list[set[str]] = []
    excluded: set[str] = set()
    for condition in properties if isinstance(properties, list) else ():
        if not isinstance(condition, dict) or condition.get("key") != "alert_id":
            continue
        if condition.get("type") not in (None, "event"):
            continue
        value = condition.get("value")
        values = {item for item in value if isinstance(item, str)} if isinstance(value, list) else set()
        operator = condition.get("operator")
        if operator in (None, "exact"):
            if isinstance(value, str):
                exact.add(value)
            elif values:
                within.append(values)
        elif operator == "is_not":
            excluded |= {value} if isinstance(value, str) else values
    if len(exact) != 1:
        return None
    (bound,) = exact
    if bound in excluded or any(bound not in allowed for allowed in within):
        return None
    return bound


# Webhook-style destination names embed the full webhook URL, whose path is a channel
# credential (Slack/Discord/Teams webhook secret). Anything that shows such a name — a
# receipt in the API, the History tooltip, or a read surface in another product — must
# keep only the host.
# No leading word boundary: a scheme glued to a word character (`hook_https://…`) is still
# a URL, and skipping it would leave the credential in the name. The match runs through an
# apostrophe and a double quote, because both are legal in a URL path and query (RFC 3986
# sub-delims) and stopping at one leaves the rest of the credential behind. It ends on a
# non-punctuation character, so a bracket or comma after the URL stays in the text, and a URL
# written inside real quotes keeps its closing quote.
_URL_IN_NAME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*://\S*[^\s'\".,;:!?)\]}>]")

_DESTINATION_NAME_SEPARATOR = " → "


def _url_host(match: re.Match[str]) -> str:
    return url_hostname(match.group(0))


def redact_urls_in_name(name: str) -> str:
    """Replace every URL in a free-text name with its host."""
    return _URL_IN_NAME_RE.sub(_url_host, name)


def _destination_display_name(name: str) -> str:
    # Names read "<product> — <alert> (<kind>) → <destination>"; keep the trailing
    # segment. rpartition, since an alert name may contain the separator too.
    _, _, destination = name.rpartition(_DESTINATION_NAME_SEPARATOR)
    return redact_urls_in_name(destination or name)


def list_active_alert_destinations(
    *, team_id: int, alert_id: str, allowed_event_ids: Collection[str]
) -> list[ActiveAlertDestination]:
    rows = _active_alert_destinations_qs(
        team_id=team_id, alert_id=alert_id, allowed_event_ids=allowed_event_ids
    ).values_list("id", "name", "template_id")
    destinations = []
    for hog_function_id, name, template_id in rows:
        spec = SPEC_BY_TEMPLATE_ID.get(template_id) if template_id else None
        destinations.append(
            ActiveAlertDestination(
                id=str(hog_function_id),
                name=_destination_display_name(name) if name else "Destination",
                destination_type=spec.type.value if spec else None,
            )
        )
    return destinations


def _allowed_event_filter(allowed_event_ids: Collection[str]) -> Q:
    if not allowed_event_ids:
        raise ValueError("allowed_event_ids must not be empty")

    event_filter = Q()
    for event_id in allowed_event_ids:
        # `type` is optional in a stored filter, and the internal events consumer matches on the id alone.
        event_filter |= Q(filters__events__contains=[{"id": event_id}])
    return event_filter


def _reload_hog_functions_after_commit(*, team_id: int, hog_function_ids: Collection[UUID]) -> None:
    serialized_ids = sorted(str(hog_function_id) for hog_function_id in hog_function_ids)
    if serialized_ids:
        transaction.on_commit(
            lambda: reload_hog_functions_on_workers(team_id=team_id, hog_function_ids=serialized_ids),
            robust=True,
        )


def produce_alert_internal_event(
    *,
    team_id: int,
    event_name: str,
    properties: dict[str, Any],
    timestamp: datetime | None = None,
    uuid: str | None = None,
    alert_id: str | None = None,
) -> ProduceResult | None:
    """`alert_id` names the alert in a failure report, for an event that carries it under another property."""
    try:
        return produce_internal_event(
            team_id=team_id,
            event=InternalEventEvent(
                event=event_name,
                distinct_id=f"team_{team_id}",
                properties=properties,
                timestamp=timestamp.isoformat() if timestamp else None,
                uuid=uuid,
            ),
        )
    except Exception as error:
        context = {
            "alert_id": alert_id or properties.get("alert_id"),
            "event_name": event_name,
            "feature": "alerts",
            "team_id": team_id,
        }
        capture_exception(error, context)
        logger.exception("Failed to enqueue alert internal event", **context)
        return None


def flush_alert_internal_events(timeout_seconds: float) -> None:
    try:
        remaining = flush_internal_events_producer(timeout_seconds)
        if remaining:
            logger.warning("Alert internal event flush timed out", remaining=remaining)
    except Exception as error:
        context = {"feature": "alerts", "phase": "notification_flush"}
        capture_exception(error, context)
        logger.exception("Failed to flush alert internal events", **context)


def alert_internal_event_delivered(
    produce_result: ProduceResult,
    *,
    team_id: int,
    alert_id: str,
    event_name: str,
) -> bool:
    try:
        produce_result.get(timeout=0)
        return True
    except Exception as error:
        context = {
            "alert_id": alert_id,
            "event_name": event_name,
            "feature": "alerts",
            "team_id": team_id,
        }
        ALERT_INTERNAL_EVENT_DELIVERY_FAILURES.labels(event_name=event_name).inc()
        logger.warning("Alert internal event was not delivered", error=str(error), **context)
        return False


def emit_alert_internal_events(
    *, team_id: int, alert_id: str, events: Sequence[AlertInternalEvent], flush_timeout_seconds: float
) -> None:
    """Produce the events and return once the broker took all of them. Raise otherwise."""
    pending = [
        (
            event.event_name,
            produce_alert_internal_event(
                team_id=team_id,
                event_name=event.event_name,
                properties=event.properties,
                timestamp=event.timestamp,
                uuid=event.uuid,
                alert_id=alert_id,
            ),
        )
        for event in events
    ]
    if not pending:
        return
    flush_alert_internal_events(flush_timeout_seconds)
    undelivered = [
        event_name
        for event_name, result in pending
        if result is None
        or not alert_internal_event_delivered(result, team_id=team_id, alert_id=alert_id, event_name=event_name)
    ]
    if undelivered:
        raise AlertInternalEventsNotDelivered(f"{len(undelivered)} of {len(pending)} alert events were not delivered")
