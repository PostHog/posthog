"""CRUD and validation for error tracking alert configurations."""

from typing import Any, Optional
from uuid import UUID

from django.db import connection, transaction
from django.db.models import QuerySet

import structlog

from posthog.integrations import IntegrationManager
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.ph_client import feature_enabled_or_false

from products.cdp.backend.facade.models import HogFunction, HogFunctionType
from products.cdp.backend.filters import compile_filters_bytecode
from products.error_tracking.backend.logic.ids import parse_uuid
from products.error_tracking.backend.models import ErrorTrackingAlert, ErrorTrackingAlertDestination

logger = structlog.get_logger(__name__)

NATIVE_ALERTS_FLAG = "error-tracking-native-alerts"

# Longest throttle window an alert may configure. Per-issue throttle claims live in
# shared Redis for exactly this long, so the API and delivery must agree on it.
MAX_THROTTLE_SECONDS = 30 * 24 * 60 * 60


def native_alerts_enabled(team_id: int) -> bool:
    try:
        # Alert rows are canonical-project-scoped, so the flag must bucket child
        # environments with their parent or per-environment ids would gate
        # differently than the rows they read.
        team_id = resolve_effective_team_id(team_id)
        return feature_enabled_or_false(
            NATIVE_ALERTS_FLAG,
            str(team_id),
            groups={"project": str(team_id)},
            group_properties={"project": {"id": str(team_id)}},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    except Exception:
        # An unreleased feature stays off when the flags service is unreachable,
        # rather than defaulting on or failing the caller.
        logger.exception("error_tracking_native_alerts_flag_check_failed", team_id=team_id)
        return False


class AlertValidationError(Exception):
    pass


def list_alerts(team_id: int) -> QuerySet[ErrorTrackingAlert]:
    return ErrorTrackingAlert.objects.for_team(team_id).prefetch_related("destinations").order_by("-created_at")


def has_issue_created_alert(team_id: int) -> bool:
    native = ErrorTrackingAlert.objects.for_team(team_id).filter(
        enabled=True, triggers__contains=[ErrorTrackingAlert.Trigger.ISSUE_CREATED]
    )
    if native.exists() and native_alerts_enabled(team_id):
        return True
    return HogFunction.objects.filter(
        team_id=team_id,
        type=HogFunctionType.INTERNAL_DESTINATION,
        enabled=True,
        deleted=False,
        filters__contains={"events": [{"id": "$error_tracking_issue_created"}]},
    ).exists()


def get_alert(team_id: int, alert_id: UUID | str) -> Optional[ErrorTrackingAlert]:
    parsed_id = parse_uuid(alert_id)
    if parsed_id is None:
        return None
    return ErrorTrackingAlert.objects.for_team(team_id).prefetch_related("destinations").filter(id=parsed_id).first()


# Delivery plans every enabled alert and destination of the team on each lifecycle
# transition, so the graph it loads must stay small.
MAX_ALERTS_PER_TEAM = 50
MAX_DESTINATIONS_PER_ALERT = 10


def _validate_destination_count(destinations: list[dict[str, Any]]) -> None:
    if len(destinations) > MAX_DESTINATIONS_PER_ALERT:
        raise AlertValidationError(f"An alert can have at most {MAX_DESTINATIONS_PER_ALERT} destinations.")


def create_alert(
    team_id: int,
    *,
    name: str,
    triggers: list[str],
    filters: dict[str, Any],
    throttle_seconds: int,
    destinations: list[dict[str, Any]],
    created_by: Optional[User],
) -> ErrorTrackingAlert:
    # Canonicalize up front so validation, the stored row, and the scoped read
    # paths (for_team) all agree on the same team id for child environments.
    team_id = resolve_effective_team_id(team_id)
    compiled_filters = compile_alert_filters(team_id, filters)
    _validate_destination_count(destinations)
    _reject_duplicate_destinations(destinations)
    for destination in destinations:
        _validate_destination(team_id, destination)

    with transaction.atomic():
        # Serializes concurrent creates for the team so the cap holds; the lock ends with the transaction.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"error_tracking_alerts:{team_id}"])
        if ErrorTrackingAlert.objects.for_team(team_id, canonical=True).count() >= MAX_ALERTS_PER_TEAM:
            raise AlertValidationError(f"A project can have at most {MAX_ALERTS_PER_TEAM} alerts.")
        alert = ErrorTrackingAlert.objects.for_team(team_id, canonical=True).create(
            team_id=team_id,
            name=name,
            triggers=triggers,
            filters=compiled_filters,
            throttle_seconds=throttle_seconds,
            created_by=created_by,
        )
        for destination in destinations:
            ErrorTrackingAlertDestination.objects.for_team(team_id, canonical=True).create(
                team_id=team_id,
                alert=alert,
                channel_type=destination["channel_type"],
                integration_id=destination["integration_id"],
                config=destination["config"],
            )
    # Refetch with destinations prefetched so the caller serializes one consistent shape.
    return ErrorTrackingAlert.objects.for_team(team_id).prefetch_related("destinations").get(id=alert.id)


def update_alert(
    team_id: int,
    alert_id: UUID | str,
    *,
    name: Optional[str] = None,
    enabled: Optional[bool] = None,
    triggers: Optional[list[str]] = None,
    filters: Optional[dict[str, Any]] = None,
    throttle_seconds: Optional[int] = None,
    destinations: Optional[list[dict[str, Any]]] = None,
) -> Optional[ErrorTrackingAlert]:
    parsed_id = parse_uuid(alert_id)
    if parsed_id is None:
        return None

    updates = (name, enabled, triggers, filters, throttle_seconds, destinations)
    if all(value is None for value in updates):
        # Nothing to change; skip the write so updated_at stays untouched.
        return get_alert(team_id, parsed_id)

    if destinations is not None:
        _validate_destination_count(destinations)
        _reject_duplicate_destinations(destinations)

    with transaction.atomic():
        # Lock the row so concurrent partial updates cannot overwrite each other's fields.
        alert = ErrorTrackingAlert.objects.for_team(team_id).select_for_update().filter(id=parsed_id).first()
        if alert is None:
            return None
        if name is not None:
            alert.name = name
        if enabled is not None:
            alert.enabled = enabled
        if triggers is not None:
            alert.triggers = triggers
        if filters is not None:
            # Validate against the stored (canonical) team id, not the raw caller id.
            alert.filters = compile_alert_filters(alert.team_id, filters)
        if throttle_seconds is not None:
            alert.throttle_seconds = throttle_seconds
        if destinations is not None:
            for destination in destinations:
                _validate_destination(alert.team_id, destination)

        alert.save()
        if destinations is not None:
            # Destinations are replaced wholesale: threads cascade with removed rows,
            # so a repointed channel starts a fresh conversation (per the alerting RFC).
            alert.destinations.all().delete()
            for destination in destinations:
                ErrorTrackingAlertDestination.objects.for_team(alert.team_id, canonical=True).create(
                    team_id=alert.team_id,
                    alert=alert,
                    channel_type=destination["channel_type"],
                    integration_id=destination["integration_id"],
                    config=destination["config"],
                )
    return get_alert(team_id, alert.id)


def delete_alert(team_id: int, alert_id: UUID | str) -> bool:
    parsed_id = parse_uuid(alert_id)
    if parsed_id is None:
        return False
    deleted, _ = ErrorTrackingAlert.objects.for_team(team_id).filter(id=parsed_id).delete()
    return deleted > 0


def _validate_filter_surface(filters: dict[str, Any], subject: str = "Alert") -> None:
    # Delivery evaluates filters without person, group, or cohort context, and
    # native alerts have no bytecode refresh when actions or test-account
    # definitions change. Reject what cannot be honored instead of silently
    # mis-evaluating it.
    unsupported_keys = [key for key in ("actions", "filter_test_accounts") if filters.get(key)]
    if unsupported_keys:
        raise AlertValidationError(f"{subject} filters do not support {', '.join(unsupported_keys)}.")
    property_lists = [filters.get("properties") or []]
    for entity in filters.get("events") or []:
        if isinstance(entity, dict):
            if entity.get("type") != "events":
                # A typeless entity compiles without its event-name predicate (a
                # match-all branch), and an action entity smuggled into the events
                # list would compile too.
                raise AlertValidationError(f"{subject} event filters must have type events, got: {entity.get('type')}.")
            # Without an event name the entity compiles to a match-all branch too.
            if not isinstance(entity.get("id"), str) or not entity["id"]:
                raise AlertValidationError(f"{subject} event filters must name an event.")
            property_lists.append(entity.get("properties") or [])
    for property_list in property_lists:
        # The compiler accepts an object here and iterating it would only yield keys,
        # so the leaf checks below would never run.
        if not isinstance(property_list, list):
            raise AlertValidationError(f"{subject} property filters must be a list.")
        for property_filter in property_list:
            # A leaf without a key makes the compiler fall back to a constant-true
            # branch, turning a "filtered" alert into a match-all.
            if not isinstance(property_filter, dict) or not isinstance(property_filter.get("key"), str):
                raise AlertValidationError(f"Each {subject.lower()} property filter must be an object with a key.")
            if property_filter.get("type") not in (None, "event"):
                raise AlertValidationError(
                    f"{subject} filters support event properties only, got: {property_filter.get('type')}."
                )
            # A leaf with a key but no value compiles to constant-true as well. An empty
            # string is a real comparison value and stays allowed.
            if property_filter.get("operator") not in ("is_set", "is_not_set") and property_filter.get("value") in (
                None,
                [],
            ):
                raise AlertValidationError(
                    f"{subject} property filter on {property_filter['key']} needs a value, or an is set / is not set operator."
                )


def compile_alert_filters(team_id: int, filters: dict[str, Any], subject: str = "Alert") -> dict[str, Any]:
    if not isinstance(filters, dict):
        raise AlertValidationError(f"{subject} filters must be an object.")
    _validate_filter_surface(filters, subject)
    team = Team.objects.get(id=team_id)
    compiled = compile_filters_bytecode(dict(filters), team)
    if compiled.get("bytecode_error"):
        raise AlertValidationError(f"Invalid filter configuration: {compiled['bytecode_error']}")
    return compiled


# Keys a stored signal source filter may carry: the property list a person writes, and the
# compiler's outputs, which a client may echo back from a read.
_SIGNAL_SOURCE_FILTER_KEYS = frozenset({"properties", "bytecode", "bytecode_error", "bytecode_contract"})


def compile_signal_source_filters(team_id: int, filters: dict[str, Any]) -> dict[str, Any]:
    """Validate and compile the Inbox error tracking source filter on the server.

    The filter applies to every lifecycle trigger, so it takes global properties only. An event
    branch would match one trigger and drop the others. Client bytecode is discarded and compiled
    again, because emission trusts the stored bytecode.
    """
    if not isinstance(filters, dict):
        raise AlertValidationError("Inbox filters must be an object.")
    unsupported_keys = sorted(set(filters) - _SIGNAL_SOURCE_FILTER_KEYS)
    if unsupported_keys:
        raise AlertValidationError(f"Inbox filters do not support {', '.join(unsupported_keys)}.")
    return compile_alert_filters(team_id, {"properties": filters.get("properties") or []}, subject="Inbox")


def _reject_duplicate_destinations(destinations: list[dict[str, Any]]) -> None:
    # Delivery fans out one notification per destination row, so two destinations
    # pointing at the same channel would double-post every notification. The
    # identity ignores display-only config keys such as channel_name on purpose.
    seen = set()
    for destination in destinations:
        config = destination.get("config")
        channel = config.get("channel") if isinstance(config, dict) else None
        key = (destination.get("channel_type"), destination.get("integration_id"), channel)
        if key in seen:
            raise AlertValidationError("Duplicate destinations are not allowed.")
        seen.add(key)


def _validate_destination(team_id: int, destination: dict[str, Any]) -> None:
    channel_type = destination.get("channel_type")
    integration_id = destination.get("integration_id")
    config = destination.get("config")
    if not isinstance(config, dict):
        raise AlertValidationError("Destination config must be an object.")
    if channel_type == ErrorTrackingAlertDestination.ChannelType.SLACK:
        if integration_id is None:
            raise AlertValidationError("Slack destinations require an integration.")
        # Integrations are stored on environment teams while alert rows live on the
        # canonical team, so accept any integration in the same project.
        project_id = Team.objects.values_list("project_id", flat=True).get(id=team_id)
        # nosemgrep: environment-model-scoped-by-project -- alert rows live on the canonical team, so a Slack integration from any environment of the project is valid
        project_team_ids = Team.objects.filter(project_id=project_id).values_list("id", flat=True)
        if not any(
            IntegrationManager.slack.oauth.get_many(project_team_id, [integration_id])
            for project_team_id in project_team_ids
        ):
            raise AlertValidationError("Slack integration not found for this project.")
        channel = config.get("channel")
        if not isinstance(channel, str) or not channel:
            raise AlertValidationError("Slack destinations require a channel id string in the config.")
    else:
        raise AlertValidationError(f"Unsupported destination channel type: {channel_type}")
