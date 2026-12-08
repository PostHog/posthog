import json
import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from functools import cached_property, partial
from typing import Any, Final, Literal, TypedDict, cast, overload
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import F, Manager, OuterRef, Prefetch, Q, QuerySet, Subquery
from django.utils import timezone

from drf_spectacular.utils import extend_schema, extend_schema_field, extend_schema_view
from pydantic import ValidationError as PydanticValidationError
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.fields import empty
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.schema import LogsAlertFilters

from posthog.hogql.errors import QueryError

from posthog.api.fields import RepeatedOrCommaSeparatedListField
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.dataclasses import frozen
from posthog.event_usage import get_event_source, report_user_action
from posthog.exceptions import as_drf_validation_error
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.models.user import User
from posthog.permissions import (
    get_authenticator_scopes,
    posthog_feature_flag_enabled,
    scopes_missing_after_legacy_fallback,
)
from posthog.queryset_paging import stable_queryset_ordering
from posthog.utils import relative_date_parse

from products.access_control.backend.facade import api as access_control_api
from products.alerts.backend.facade.destinations import (
    choose_delivery_path,
    configured_destination_template_ids,
    create_alert_destination_hog_functions,
    customize_source_destination,
    customized_alert_destination_ids,
    destination_template_id,
    list_alert_destination_groups,
    owned_alert_destination_ids,
    redact_destination_data,
    reset_source_destination,
    soft_delete_alert_destinations,
    validate_destination_data,
)
from products.alerts_platform.backend.facade.api import (
    copied_by_source_rows,
    delete_source_destination_rows,
    history_by_public_id,
    list_source_destinations,
    recent_destination_sends,
    record_managed_request,
    record_source_destination,
    redact_destination_data as redact_platform_destination_data,
    reset_broken,
    runtime_by_public_id,
    standalone_destination_types,
)
from products.alerts_platform.backend.facade.contracts import (
    MANAGED_READ_HEADER,
    MANAGED_VIA_HELP,
    AlertDestinationData,
    AlertDestinationValidationError,
    DestinationType,
    Grouping,
    GroupingMode,
    InvalidPlatformAlertEdit,
    PagerDutyRegion,
    PagerDutySeverity,
    PlatformAlertConfigurationView,
    PlatformAlertCreateRefused,
    PlatformAlertHistory,
    PlatformAlertRuntime,
    SourceKind,
    StoredAlertDestination,
)
from products.alerts_platform.backend.facade.enums import DeliveryPath, ManagedClient, PlatformAlertState
from products.alerts_platform.backend.facade.scheduling import validate_and_normalize_schedule_restriction
from products.alerts_platform.backend.presentation.views.platform_alert import (
    RULE_ANNOTATIONS_HELP,
    RULE_LABELS_HELP,
    GroupingSerializer,
)
from products.alerts_platform.backend.presentation.views.schedule_restriction import ScheduleRestrictionField
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource as AuthorizationResource
from products.authorization.backend.facade.enums import (
    Action as AuthorizationAction,
    ResourceType,
)
from products.logs.backend.alert_check_query import AlertCheckQuery, BucketedCount
from products.logs.backend.alert_destinations import (
    LOGS_ALERT_EVENT_IDS,
    LOGS_DESTINATION_TYPES,
    build_logs_destination_configs,
    logs_destination_event_kinds,
    row_event_kinds,
)
from products.logs.backend.alert_state_machine import (
    AlertCheckOutcome,
    AlertSnapshot,
    AlertState,
    CheckResult,
    IncidentCloseReason,
    InvalidTransition,
    NotificationAction,
    apply_disable,
    apply_enable,
    apply_outcome,
    apply_snooze,
    apply_threshold_change,
    apply_unsnooze,
    apply_user_reset,
    evaluate_alert_check,
)
from products.logs.backend.facade.api import (
    ALLOWED_WINDOW_MINUTES,
    MAX_MERGED_EVENT_ROWS,
    PLATFORM_CONTROL_KINDS,
    AlertLimitReached,
    PlatformCheckRow,
    PlatformControlBoundary,
    PlatformControlRow,
    PlatformControlTimeline,
    claim_alert_slot,
    close_incident_on_commit,
    first_check_at,
    has_any_filter,
    logs_state_of_platform,
    next_allowed_check_at,
    platform_check_rows,
    platform_control_rows,
    platform_control_timelines,
    reads_pipeline_logs,
)
from products.logs.backend.facade.platform_ownership import (
    create_native,
    creates_native_alert,
    delete_alert,
    delete_native,
    locked_alert_view,
    native_alert_keys,
    native_alert_view,
    native_alert_views,
    on_created,
    owned_copy_alert_keys,
    owned_copy_views,
    refuse_platform_only_settings,
    update_native,
)
from products.logs.backend.facade.queries import validate_nested_filter_groups
from products.logs.backend.models import MAX_EVALUATION_PERIODS, LogsAlertConfiguration, LogsAlertEvent
from products.logs.backend.presentation.views.terraform_provider_gate import refuse_untrackable_terraform_create

MAX_SIMULATE_LOOKBACK_DAYS = 30
MAX_SIMULATE_BUCKETS = 15_000
MAX_DESTINATION_IDS_PER_DELETE_REQUEST = 100


_MANAGED_CLIENT_SOURCES: Final = frozenset(client.value for client in ManagedClient)


class LogsAlertListQuerySerializer(serializers.Serializer):
    created_by = serializers.UUIDField(
        required=False,
        help_text="Only return log alerts created by the user with this UUID.",
    )


STATE_TIMELINE_LOOKBACK_HOURS = 24
# Mirrors LogsAlertConfiguration.check_interval_minutes' default — used as the
# simulate endpoint's default cadence so it matches production when callers
# don't override it.
DEFAULT_CHECK_INTERVAL_MINUTES = 5
_SENTINEL: Final = object()
_NOT_ANNOTATED: Final = object()
_SINGLE_INSTANCE: Final = Grouping()
LOGS_ALERTS_GROUPING_FLAG: Final = "logs-alerts-grouping"
GROUPING_NOT_ENABLED: Final = "Grouping isn't available for this project yet. Set the mode to single to save the alert."


def _any_field_changed(instance: LogsAlertConfiguration, validated_data: dict, fields: set[str]) -> bool:
    return any(f in validated_data and validated_data[f] != getattr(instance, f) for f in fields)


class LogsAlertStateIntervalSerializer(serializers.Serializer):
    start = serializers.DateTimeField(help_text="Interval start (UTC, inclusive).")
    end = serializers.DateTimeField(help_text="Interval end (UTC, exclusive).")
    state = serializers.ChoiceField(
        choices=LogsAlertConfiguration.State.choices,
        help_text="Alert state during this interval.",
    )
    enabled = serializers.BooleanField(
        help_text="Whether the alert was enabled during this interval. Disabled alerts keep their state but are inactive.",
    )


class StateInterval(TypedDict):
    start: datetime
    end: datetime
    state: str
    enabled: bool


def _state_timeline_window_bounds() -> tuple[datetime, datetime]:
    # Pixel-precise window — no hour quantization, since the frontend maps each event
    # timestamp to an x-coordinate directly.
    end = datetime.now(UTC)
    return end - dt.timedelta(hours=STATE_TIMELINE_LOOKBACK_HOURS), end


@extend_schema_field(LogsAlertFilters)  # type: ignore[arg-type]
class LogsAlertFiltersField(serializers.JSONField):
    """JSONField typed against the `LogsAlertFilters` Pydantic schema.

    Annotating with `@extend_schema_field(LogsAlertFilters)` is what makes the
    generated OpenAPI spec — and downstream MCP zod schemas — surface the actual
    shape (severityLevels / serviceNames / filterGroup) to API consumers and AI
    agents, instead of an opaque `JSONField` blob. Validating with
    `model_validate` on write rejects shape errors at the API boundary so the
    alerting worker never sees a structurally invalid `filterGroup`.
    """

    def to_internal_value(self, data: dict | list) -> dict:
        value = super().to_internal_value(data)
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        try:
            filters = LogsAlertFilters.model_validate(value)
        except PydanticValidationError as e:
            first = e.errors()[0]
            location = ".".join(str(p) for p in first["loc"]) or "filters"
            raise serializers.ValidationError(f"Invalid filters shape at `{location}`: {first['msg']}") from e
        if filters.filterGroup is not None:
            try:
                validate_nested_filter_groups(filters.filterGroup)
            except QueryError as e:
                raise serializers.ValidationError(str(e)) from e
        return value


class LogsAlertDestinationResponseSerializer(serializers.Serializer):
    hog_function_ids = serializers.ListField(child=serializers.UUIDField())


class LogsAlertCreatedDestinationResponseSerializer(LogsAlertDestinationResponseSerializer):
    id = serializers.UUIDField(
        allow_null=True,
        help_text=(
            "The new destination's ID on the alerts platform, the `id` that listing the alert's destinations "
            "shows. Delete the destination by passing it in `destination_ids`. Null when the alert is not on "
            "the alerts platform, in which case `hog_function_ids` identifies the destination."
        ),
    )


class LogsAlertDestinationConfigSerializer(LogsAlertDestinationResponseSerializer):
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text=(
            "The HogFunction IDs that delete this destination as a group. A destination moved off HogFunctions "
            "keeps the IDs it had, though those HogFunctions are deleted."
        ),
    )
    id = serializers.UUIDField(
        allow_null=True,
        help_text=(
            "The destination's ID on the alerts platform. Null for a destination added before the platform kept "
            "one, which `hog_function_ids` identifies instead. A destination added with no HogFunctions has an "
            "empty `hog_function_ids`, and is deleted by this ID."
        ),
    )
    type = serializers.ChoiceField(choices=LOGS_DESTINATION_TYPES, help_text="Notification destination type.")
    enabled = serializers.BooleanField(
        help_text=(
            "Whether every HogFunction in the group is enabled, so the destination notifies for all "
            "alert event kinds. This is the stored setting: a destination PostHog stopped delivering "
            "to after repeated failures still reads as true."
        )
    )
    message_customized = serializers.BooleanField(
        help_text=(
            "Whether any HogFunction in the group sends something other than the stock message, "
            "such as an edited body, headers, method or code. A customized destination sends exactly "
            "what its HogFunctions build."
        )
    )
    slack_workspace_id = serializers.IntegerField(required=False)
    slack_channel_id = serializers.CharField(required=False)
    slack_channel_name = serializers.CharField(
        required=False,
        help_text="The Slack channel's name when the destination was added. Absent for older destinations.",
    )
    webhook_url = serializers.CharField(
        required=False,
        help_text="Webhook endpoint reduced to scheme and host. The path, query and userinfo carry the secret.",
    )
    pagerduty_routing_key = serializers.CharField(
        required=False,
        help_text="PagerDuty integration key reduced to its last four characters.",
    )
    pagerduty_severity = serializers.ChoiceField(
        choices=[choice.value for choice in PagerDutySeverity],
        required=False,
        help_text="Severity of the PagerDuty incident.",
    )
    pagerduty_region = serializers.ChoiceField(
        choices=[choice.value for choice in PagerDutyRegion],
        required=False,
        help_text="PagerDuty service region the events go to.",
    )


_PLATFORM_RUNTIME_CONTEXT_KEY: Final = "platform_runtime"
_ROW_DESTINATION_TYPES_CONTEXT_KEY: Final = "row_destination_types"
_PLATFORM_HISTORY_CONTEXT_KEY: Final = "platform_history"
_PLATFORM_CONTROL_CONTEXT_KEY: Final = "platform_control"


def _platform_runtime_of(alerts: list[LogsAlertConfiguration]) -> dict[UUID, PlatformAlertRuntime]:
    owned = [alert for alert in alerts if alert.platform_owned]
    if not owned:
        return {}
    return runtime_by_public_id(team_id=owned[0].team_id, public_ids=[alert.id for alert in owned])


def _row_destination_types_of(alerts: list[LogsAlertConfiguration]) -> dict[UUID, frozenset[str]]:
    # Only the platform sends a destination row, so an alert the logs stack evaluates has none to show.
    owned = [alert for alert in alerts if alert.platform_owned]
    if not owned:
        return {}
    return standalone_destination_types(team_id=owned[0].team_id, public_ids=[alert.id for alert in owned])


class PlatformHistoryUnavailable(APIException):
    status_code = 503
    default_detail = "Couldn't load alert history. Try again in a minute."
    default_code = "platform_history_unavailable"


def _read_platform_history[T](read: Callable[[], T]) -> T:
    # The logs rows stopped moving at the cutover, so an error is a better answer than their stale history.
    try:
        return read()
    except Exception as error:
        capture_exception(error)
        raise PlatformHistoryUnavailable() from error


def _platform_history_of(
    alerts: list[LogsAlertConfiguration], window: tuple[datetime, datetime]
) -> dict[UUID, PlatformAlertHistory]:
    """Raises `PlatformHistoryUnavailable` when ClickHouse fails."""
    owned = [alert for alert in alerts if alert.platform_owned]
    if not owned:
        return {}
    return _read_platform_history(
        lambda: history_by_public_id(
            team_id=owned[0].team_id,
            public_ids=[alert.id for alert in owned],
            since=window[0],
            until=window[1],
        )
    )


def _platform_control_of(
    alerts: list[LogsAlertConfiguration], window: tuple[datetime, datetime]
) -> dict[UUID, PlatformControlTimeline]:
    """Raises `PlatformHistoryUnavailable` when ClickHouse fails."""
    owned = [alert for alert in alerts if alert.platform_owned]
    if not owned:
        return {}
    return _read_platform_history(
        lambda: platform_control_timelines(
            team_id=owned[0].team_id, alert_ids=[alert.id for alert in owned], since=window[0], until=window[1]
        )
    )


# Set by the viewset for a response to a write that has committed. A history read that fails there must not
# turn the committed write into an error, because a client that retries a create would create a second alert.
_HISTORY_OPTIONAL_CONTEXT_KEY: Final = "platform_history_optional"
_WRITE_ACTIONS: Final = frozenset({"create", "update", "partial_update", "reset"})
# Set by the list serializer, whose alerts reach the child serializer already shown from their copies.
_COPIES_SHOWN_CONTEXT_KEY: Final = "platform_copies_shown"
_ROW_ANNOTATIONS: Final = ("_state_timeline_events", "_latest_error_message", "_pre_window_toggle_kind")


def _platform_alert(
    view: PlatformAlertConfigurationView, *, team_id: int, row: LogsAlertConfiguration | None = None
) -> LogsAlertConfiguration:
    """An alert the platform keeps, in the shape the serializer reads from a listed logs row.

    Every setting, the snooze, the creator and the first enable come from `view`. `row` is the alert's
    logs row when it has one, and adds what the platform's copy does not hold: the id the alert is
    known by, when the alert was created, and its logs history."""
    alert = LogsAlertConfiguration.from_platform_view(view, team_id=team_id, now=timezone.now())
    if row is None:
        # No logs check ever ran, so there is no logs event.
        for annotation in _ROW_ANNOTATIONS:
            setattr(alert, annotation, [] if annotation == "_state_timeline_events" else None)
        return alert
    alert.id = row.id
    # The copy was made at the team's cutover, later than the alert.
    alert.created_at = row.created_at
    alert.owner_changed_at = row.owner_changed_at
    # The newest check when the platform made none in the timeline window.
    alert.last_checked_at = row.last_checked_at
    alert._state.adding = False
    for annotation in _ROW_ANNOTATIONS:
        if hasattr(row, annotation):
            setattr(alert, annotation, getattr(row, annotation))
    return alert


def _with_creators(alerts: list[LogsAlertConfiguration]) -> list[LogsAlertConfiguration]:
    """Loads the creators of alerts built from the platform's views, which have no queryset to prefetch
    them with."""
    creators = User.objects.in_bulk({alert.created_by_id for alert in alerts if alert.created_by_id})
    for alert in alerts:
        alert.created_by = creators.get(alert.created_by_id) if alert.created_by_id else None
    return alerts


def _shown_from_copies(alerts: list[LogsAlertConfiguration]) -> list[LogsAlertConfiguration]:
    """`alerts` with each logs row the platform owns shown from its copy, in one platform read for all."""
    rows = [alert for alert in alerts if alert.platform_owned and not alert.has_no_logs_row]
    if not rows:
        return alerts
    copies = owned_copy_views(rows[0].team_id, [row.id for row in rows])
    shown = {
        row.id: _platform_alert(copy, team_id=row.team_id, row=row)
        for row in rows
        if (copy := copies.get(row.id)) is not None
    }
    _with_creators(list(shown.values()))
    return [shown.get(alert.id, alert) for alert in alerts]


class LogsAlertConfigurationListSerializer(serializers.ListSerializer):
    def to_representation(self, data: Any) -> list[dict[str, Any]]:
        alerts = _shown_from_copies(list(data.all() if isinstance(data, Manager) else data))
        self.context[_COPIES_SHOWN_CONTEXT_KEY] = True
        # One platform read of each kind for the page, which the child serializer finds in the
        # shared context.
        self.context[_PLATFORM_RUNTIME_CONTEXT_KEY] = _platform_runtime_of(alerts)
        self.context[_ROW_DESTINATION_TYPES_CONTEXT_KEY] = _row_destination_types_of(alerts)
        window = self.context.get("state_timeline_window") or _state_timeline_window_bounds()
        self.context[_PLATFORM_HISTORY_CONTEXT_KEY] = _platform_history_of(alerts, window)
        self.context[_PLATFORM_CONTROL_CONTEXT_KEY] = _platform_control_of(alerts, window)
        return super().to_representation(alerts)


# Kinds of the boundaries a moved alert's timeline adds to the logs event kinds.
_PLATFORM_CHANGE: Final = "platform_change"
_SNOOZE_EXPIRY: Final = "snooze_expiry"
_SNOOZE_KINDS: Final = (LogsAlertEvent.Kind.SNOOZE, LogsAlertEvent.Kind.UNSNOOZE)
# From the platform's oldest change on, a logs row of one of these kinds is a second copy of a
# platform row. A handback is not one of them, because the platform holds one only as a copy.
_PLATFORM_RECORDED_KINDS: Final = PLATFORM_CONTROL_KINDS - {LogsAlertEvent.Kind.HANDBACK}

_PLATFORM_TIMELINE_LOGS_KINDS: Final = (
    LogsAlertEvent.Kind.ENABLE,
    LogsAlertEvent.Kind.DISABLE,
    LogsAlertEvent.Kind.RESET,
    *_SNOOZE_KINDS,
)


@frozen
class _TimelineEvent:
    """A boundary of a moved alert's timeline, in the shape the timeline walk reads."""

    kind: str
    created_at: datetime
    state_before: str
    state_after: str


class LogsAlertGroupingSerializer(GroupingSerializer):
    """How a logs alert splits its results into instances."""

    # The logs row has no grouping column. Every alert reads as single here, and `to_representation`
    # of the alert serializer replaces it with the platform copy's grouping for an alert the platform owns.
    def get_attribute(self, instance: LogsAlertConfiguration) -> Grouping:
        return _SINGLE_INSTANCE


class PlatformCopyDictField(serializers.DictField):
    # The logs row has no column for this field. `to_representation` of the alert serializer replaces
    # the empty value with the platform copy's value for an alert the platform owns.
    def get_attribute(self, instance: LogsAlertConfiguration) -> dict[str, str]:
        return {}


class PlatformCopyBooleanField(serializers.BooleanField):
    # The logs row has no column for this field, and the logs stack always sends a resolve.
    # `to_representation` of the alert serializer replaces it with the platform copy's value for an
    # alert the platform owns.
    # A form body that leaves the field out keeps the stored value. DRF would otherwise read it as false.
    default_empty_html = empty

    def get_attribute(self, instance: LogsAlertConfiguration) -> bool:
        return True


def pipeline_logs_hidden(*, team_id: int, user: object, filters: dict) -> bool:
    if not reads_pipeline_logs(filters):
        return False
    return bool(
        access_control_api.get_restricted_properties_with_group_type_index_for_team(
            team_id=team_id, user=user if isinstance(user, User) else None
        )
    )


def require_pipeline_log_access(*, team_id: int, user: object, filters: dict) -> None:
    # Scheduled checks ignore property rules, so this is what keeps restricted members off pipeline logs.
    if pipeline_logs_hidden(team_id=team_id, user=user, filters=filters):
        raise PermissionDenied(
            "Your property access permissions do not allow alerts on pipeline logs. "
            "Pick the services this alert watches, without PostHog pipeline services."
        )


def _same_value(a: object, b: object) -> bool:
    # Python counts 1, 1.0 and True as equal, but a filter matches each as different text.
    if isinstance(a, dict | list) or isinstance(b, dict | list):
        return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)
    return a == b


# What a member who cannot see pipeline logs may still change on an alert that reads them. Anything that
# moves when or how a check decides would show the hidden counts through the alert's state.
_NAME_AND_PAUSE_FIELDS = frozenset({"name", "enabled", "snooze_until"})
# Each with the value the API shows for an alert the platform does not own.
_PLATFORM_RUNTIME_FIELDS: dict[str, bool | None] = {
    "grouping": None,
    "labels": None,
    "annotations": None,
    "send_resolved": True,
}


class LogsAlertConfigurationSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(
        read_only=True,
        help_text="Unique identifier for this alert.",
    )
    name = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text="Human-readable name for this alert. Defaults to 'Untitled alert' on create when omitted.",
    )
    enabled = serializers.BooleanField(
        default=True,
        help_text="Whether the alert is actively being evaluated. Disabling resets the state to not_firing.",
    )
    filters = LogsAlertFiltersField(
        required=False,
        help_text="Filter criteria — subset of LogsViewerFilters. Must contain at least one of: "
        "severityLevels (list of severity strings), serviceNames (list of service name strings), "
        "or filterGroup (property filter group object). May be empty on draft alerts (enabled=false).",
    )
    threshold_count = serializers.IntegerField(
        min_value=0,
        default=100,
        help_text="Number of matching log entries that constitutes a threshold breach within the evaluation window. Defaults to 100. Use 0 with the 'above' operator to fire on any matching log.",
    )
    first_enabled_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the alert was first enabled. Null means the alert is still in draft state.",
    )
    threshold_operator = serializers.ChoiceField(
        choices=LogsAlertConfiguration.ThresholdOperator.choices,
        default=LogsAlertConfiguration.ThresholdOperator.ABOVE,
        help_text="Whether the alert fires when the count is above or below the threshold.",
    )
    window_minutes = serializers.IntegerField(
        default=5,
        help_text="Time window in minutes over which log entries are counted. Allowed values: 5, 10, 15, 30, 60.",
    )
    check_interval_minutes = serializers.IntegerField(
        read_only=True,
        help_text="How often the alert is evaluated, in minutes. Server-managed.",
    )
    state = serializers.ChoiceField(
        choices=LogsAlertConfiguration.State.choices,
        read_only=True,
        help_text="Current alert state: not_firing, firing, pending_resolve, errored, or snoozed. Server-managed.",
    )
    evaluation_periods = serializers.IntegerField(
        default=1,
        min_value=1,
        max_value=MAX_EVALUATION_PERIODS,
        help_text="Total number of check periods in the sliding evaluation window for firing (M in N-of-M).",
    )
    datapoints_to_alarm = serializers.IntegerField(
        default=1,
        min_value=1,
        max_value=MAX_EVALUATION_PERIODS,
        help_text="How many periods within the evaluation window must breach the threshold to fire (N in N-of-M).",
    )
    cooldown_minutes = serializers.IntegerField(
        default=0,
        min_value=0,
        help_text=(
            "Minimum minutes between notifications. The alert notifies once when it starts firing and once "
            "when it resolves. It does not notify again on each check while it stays firing. A fire or resolve "
            "notification inside the cooldown is skipped. Cooldown does not apply to PagerDuty incidents. "
            "0 means no minimum."
        ),
    )
    schedule_restriction = ScheduleRestrictionField(
        required=False,
        allow_null=True,
        help_text="Blocked local time windows when the alert must not run. Times use the project timezone. Null disables quiet hours.",
    )
    snooze_until = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="ISO 8601 timestamp until which the alert is snoozed. Set to null to unsnooze.",
    )
    next_check_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the next evaluation is scheduled. Server-managed.",
    )
    last_notified_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the last notification was sent. Server-managed.",
    )
    last_checked_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the alert was last evaluated. Server-managed.",
    )
    consecutive_failures = serializers.IntegerField(
        read_only=True,
        help_text="Number of consecutive evaluation failures. Resets on success. Server-managed.",
    )
    last_error_message = serializers.SerializerMethodField(
        help_text=(
            "Error message from the most recent errored check, or null if the alert's "
            "most recent check was successful. Sourced from LogsAlertEvent without "
            "denormalization so retention-aware cleanup rules stay the only source of truth. "
            "For an alert the alerts platform evaluates, sourced from the platform's check history."
        ),
    )
    created_at = serializers.DateTimeField(
        read_only=True,
        help_text="When the alert was created.",
    )
    created_by = UserBasicSerializer(read_only=True)
    updated_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the alert was last modified.",
    )
    state_timeline = serializers.SerializerMethodField(
        help_text=(
            f"Continuous state intervals over the last {STATE_TIMELINE_LOOKBACK_HOURS}h, ordered oldest-first. "
            "Each interval covers a span during which (state, enabled) was constant. Derived from "
            "LogsAlertEvent rows walked in chronological order; consecutive identical intervals are "
            "collapsed. For an alert the alerts platform evaluates, state changes come from the "
            "platform's check history instead. Drives the 'Last 24h' status bar on the alert list."
        ),
    )
    destination_types = serializers.SerializerMethodField(
        help_text=(
            "Notification destination types configured for this alert — e.g. 'slack', 'webhook'. "
            "Empty list means no notifications will fire. One or more destinations should be added "
            "after creating an alert."
        ),
    )
    grouping = LogsAlertGroupingSerializer(
        required=False,
        help_text=(
            "How the alert splits its results into instances. Mode single keeps one instance for the whole "
            "alert. Mode by_result_labels with keys service_name and/or severity_text keeps one instance per "
            "service or severity, each firing and resolving on its own, and needs threshold_operator above. "
            "Only an alert the alerts platform evaluates can group. Any other alert reads as single and "
            "rejects a different value. Omit it on update to keep the current grouping. Changing the keys "
            "deletes the existing instances and closes their notification threads without a message."
        ),
    )
    labels = PlatformCopyDictField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            f"{RULE_LABELS_HELP} Alert routes match on labels to send the alert to shared receivers. Only an "
            "alert the alerts platform evaluates can have labels. Any other alert reads as empty and rejects "
            "a value. Omit it on update to keep the current labels. A value replaces all of them."
        ),
    )
    annotations = PlatformCopyDictField(
        child=serializers.CharField(trim_whitespace=False),
        required=False,
        help_text=(
            f"{RULE_ANNOTATIONS_HELP} Notifications show annotations. Only an alert the alerts platform "
            "evaluates can have annotations. Any other alert reads as empty and rejects a value. Omit it on "
            "update to keep the current annotations. A value replaces all of them."
        ),
    )
    send_resolved = PlatformCopyBooleanField(
        required=False,
        help_text=(
            "Whether the alert's destinations get a message when the alert resolves. Incident destinations "
            "such as PagerDuty always get the resolve, so their incidents close. Only an alert the alerts "
            "platform evaluates can turn it off. Any other alert reads as true and rejects false. Omit it on "
            "update to keep the current value."
        ),
    )
    managed_via = serializers.SerializerMethodField(help_text=MANAGED_VIA_HELP)
    platform_owned = serializers.BooleanField(
        read_only=True,
        help_text=(
            "Whether the alerts platform evaluates this alert and sends its notifications. Only such an "
            "alert can set labels, annotations, or a grouping other than single."
        ),
    )

    @extend_schema_field(LogsAlertStateIntervalSerializer(many=True))
    def get_state_timeline(self, obj: LogsAlertConfiguration) -> list[StateInterval]:
        window = self.context.get("state_timeline_window") or _state_timeline_window_bounds()
        return self._state_intervals(obj, self._timeline_events(obj, window[0]), obj.state, window)

    def _timeline_events(self, obj: LogsAlertConfiguration, window_start: datetime) -> list[LogsAlertEvent]:
        # Events are prefetched as `_state_timeline_events` on the list endpoint; fall
        # back to a direct query for callers that build this serializer outside the viewset
        # (admin, tests).
        events = getattr(obj, "_state_timeline_events", None)
        if events is None:
            events = list(
                LogsAlertEvent.objects.filter(alert=obj, created_at__gte=window_start)
                .order_by("created_at")
                .only("kind", "created_at", "state_before", "state_after")
            )
        return events

    def _platform_state_timeline(
        self,
        obj: LogsAlertConfiguration,
        history: PlatformAlertHistory | None,
        control: PlatformControlTimeline | None,
        platform_state: PlatformAlertState,
        window: tuple[datetime, datetime],
    ) -> list[StateInterval]:
        """The timeline of an alert the platform owns.

        The platform's history holds the state changes, and its control-plane changes hold the
        toggles, the snoozes and the resets. An alert with a logs row also has those in
        LogsAlertEvent. From the platform's oldest kept change on, a logs row of a kind the platform
        records is a second copy and is left out, as on the events list. Older logs rows are the only
        record of their changes, so they stay. A reset moves no check, so its row is the only record
        that the platform state went back to not firing. Logs check rows are left out, because the
        logs stack only shadows an alert the platform owns.

        Each logs event keeps its own time, and the state shown at any moment is snoozed while a
        snooze holds, else the platform's state. A snooze that expired leaves no event, so only
        the current snooze's `snooze_until` can end one inside the window.
        """
        window_start, window_end = window
        logs_events: list[LogsAlertEvent | PlatformControlBoundary] = [
            event
            for event in self._timeline_events(obj, window_start)
            if event.kind in _PLATFORM_TIMELINE_LOGS_KINDS
            and (control is None or event.kind not in _PLATFORM_RECORDED_KINDS or event.created_at < control.oldest_at)
        ]
        if control is not None:
            logs_events.extend(change for change in control.changes if change.kind in _PLATFORM_TIMELINE_LOGS_KINDS)
            logs_events.sort(key=lambda event: event.created_at)
        snooze_events = [event for event in logs_events if event.kind in _SNOOZE_KINDS]

        # Each boundary is (time, kind, the platform state it moves to or None).
        boundaries: list[tuple[datetime, str, PlatformAlertState | None]] = [
            (change.occurred_at, _PLATFORM_CHANGE, change.state)
            for change in (history.state_changes if history is not None else ())
        ]
        boundaries.extend((event.created_at, event.kind, None) for event in logs_events)
        snooze_until = obj.snooze_until
        if (
            snooze_until is not None
            and window_start < snooze_until < window_end
            and not any(event.created_at >= snooze_until for event in snooze_events)
        ):
            boundaries.append((snooze_until, _SNOOZE_EXPIRY, None))
        boundaries.sort(key=lambda boundary: boundary[0])

        if history is not None and history.state_changes:
            platform_state = history.state_changes[0].previous_state
        if snooze_events:
            snoozed = snooze_events[0].kind == LogsAlertEvent.Kind.UNSNOOZE
        else:
            # No snooze change in the window, so a snooze that ends after its start began before it.
            snoozed = snooze_until is not None and snooze_until > window_start

        def shown() -> str:
            if snoozed:
                return LogsAlertConfiguration.State.SNOOZED
            return logs_state_of_platform(
                platform_state, logs_state=obj.state, snooze_until=None, at=window_start
            ).value

        events: list[_TimelineEvent] = []
        for at, kind, moved_to in boundaries:
            before = shown()
            if moved_to is not None:
                platform_state = moved_to
            elif kind == LogsAlertEvent.Kind.RESET:
                platform_state = PlatformAlertState.NOT_FIRING
            elif kind == LogsAlertEvent.Kind.SNOOZE:
                snoozed = True
            elif kind in (LogsAlertEvent.Kind.UNSNOOZE, _SNOOZE_EXPIRY):
                snoozed = False
            events.append(_TimelineEvent(kind=kind, created_at=at, state_before=before, state_after=shown()))
        return self._state_intervals(
            obj, events, shown(), window, pre_window_toggle=control.toggle_before if control is not None else None
        )

    def _state_intervals(
        self,
        obj: LogsAlertConfiguration,
        events: Sequence[LogsAlertEvent | _TimelineEvent],
        fallback_state: str,
        window: tuple[datetime, datetime],
        *,
        pre_window_toggle: str | None = None,
    ) -> list[StateInterval]:
        window_start, window_end = window

        # Seed state at window_start: the first in-window event tells us what state was
        # active just before it fired. Fallback to the alert's current state when there are
        # no events at all in the window.
        seed_state = events[0].state_before if events else fallback_state

        # Seed enabled at window_start: prefer the latest ENABLE/DISABLE at-or-before
        # window_start (annotated on the queryset), then infer from the first in-window
        # toggle (opposite kind), else fall back to alert.enabled (constant if never toggled).
        # A toggle the platform recorded is newer than any logs toggle the timeline still shows.
        seed_toggle: object = pre_window_toggle
        if seed_toggle is None:
            seed_toggle = getattr(obj, "_pre_window_toggle_kind", _NOT_ANNOTATED)
        if seed_toggle is _NOT_ANNOTATED:
            seed_toggle = (
                LogsAlertEvent.objects.filter(
                    alert=obj,
                    kind__in=(LogsAlertEvent.Kind.ENABLE, LogsAlertEvent.Kind.DISABLE),
                    created_at__lt=window_start,
                )
                .order_by("-created_at")
                .values_list("kind", flat=True)
                .first()
            )
        if seed_toggle is not None:
            seed_enabled = seed_toggle == LogsAlertEvent.Kind.ENABLE
        else:
            first_in_window_toggle = next(
                (e for e in events if e.kind in (LogsAlertEvent.Kind.ENABLE, LogsAlertEvent.Kind.DISABLE)),
                None,
            )
            if first_in_window_toggle is not None:
                # Before a toggle fired, enabled was the opposite of what the toggle set it to.
                seed_enabled = first_in_window_toggle.kind == LogsAlertEvent.Kind.DISABLE
            else:
                seed_enabled = obj.enabled

        intervals: list[StateInterval] = []
        current_start = window_start
        current_state = seed_state
        current_enabled = seed_enabled

        for event in events:
            if event.kind == LogsAlertEvent.Kind.ENABLE:
                new_enabled, new_state = True, event.state_after
            elif event.kind == LogsAlertEvent.Kind.DISABLE:
                new_enabled, new_state = False, event.state_after
            else:
                new_enabled, new_state = current_enabled, event.state_after

            if new_state == current_state and new_enabled == current_enabled:
                continue

            intervals.append(
                {
                    "start": current_start,
                    "end": event.created_at,
                    "state": current_state,
                    "enabled": current_enabled,
                }
            )
            current_start = event.created_at
            current_state = new_state
            current_enabled = new_enabled

        intervals.append(
            {
                "start": current_start,
                "end": window_end,
                "state": current_state,
                "enabled": current_enabled,
            }
        )
        return intervals

    @extend_schema_field(serializers.ListField(child=serializers.ChoiceField(choices=LOGS_DESTINATION_TYPES)))
    def get_destination_types(self, obj: LogsAlertConfiguration) -> list[str]:
        # N+1 is acceptable: max 20 alerts per team, each query a fast indexed lookup.
        configured_template_ids = configured_destination_template_ids(
            team_id=obj.team_id,
            alert_id=str(obj.id),
            allowed_event_ids=LOGS_ALERT_EVENT_IDS,
        )
        row_types_by_alert = self.context.get(_ROW_DESTINATION_TYPES_CONTEXT_KEY)
        if row_types_by_alert is None:
            row_types_by_alert = _row_destination_types_of([obj])
        row_types = row_types_by_alert.get(obj.id, frozenset())
        return sorted(
            destination_type.value
            for destination_type in LOGS_DESTINATION_TYPES
            if destination_template_id(destination_type) in configured_template_ids or destination_type in row_types
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_last_error_message(self, obj: LogsAlertConfiguration) -> str | None:
        # The viewset annotates `_latest_error_message` via Subquery to avoid N+1 on list.
        # Fallback direct query covers callers that construct this serializer outside the
        # viewset (tests, admin actions).
        annotated = getattr(obj, "_latest_error_message", _NOT_ANNOTATED)
        if annotated is not _NOT_ANNOTATED:
            # Subquery annotation yields either the error_message string or None.
            return cast(str | None, annotated)
        return (
            LogsAlertEvent.objects.filter(
                alert=obj,
                kind=LogsAlertEvent.Kind.CHECK,
                error_message__isnull=False,
            )
            .order_by("-created_at")
            .values_list("error_message", flat=True)
            .first()
        )

    def to_representation(self, instance: LogsAlertConfiguration) -> dict[str, Any]:
        if not self.context.get(_COPIES_SHOWN_CONTEXT_KEY):
            (instance,) = _shown_from_copies([instance])
        data = super().to_representation(instance)
        if not instance.platform_owned:
            return data
        # The platform evaluates an alert it owns, so its logs row does not move.
        runtimes = self.context.get(_PLATFORM_RUNTIME_CONTEXT_KEY)
        if runtimes is None:
            runtimes = _platform_runtime_of([instance])
        runtime = runtimes.get(instance.id)
        if runtime is None:
            return data
        data["state"] = logs_state_of_platform(
            runtime.state, logs_state=instance.state, snooze_until=instance.snooze_until, at=timezone.now()
        ).value
        data["consecutive_failures"] = runtime.consecutive_failures
        data["grouping"] = self.fields["grouping"].to_representation(runtime.grouping)
        data["labels"] = self.fields["labels"].to_representation(runtime.labels)
        data["annotations"] = self.fields["annotations"].to_representation(runtime.annotations)
        data["send_resolved"] = runtime.send_resolved
        data["managed_via"] = {
            client: self.fields["created_at"].to_representation(at) for client, at in runtime.managed_via.items()
        }
        data["next_check_at"] = self.fields["next_check_at"].to_representation(runtime.next_check_at)
        data["last_notified_at"] = self.fields["last_notified_at"].to_representation(runtime.last_notified_at)

        window = self.context.get("state_timeline_window") or _state_timeline_window_bounds()
        try:
            histories = self.context.get(_PLATFORM_HISTORY_CONTEXT_KEY)
            if histories is None:
                histories = _platform_history_of([instance], window)
            controls = self.context.get(_PLATFORM_CONTROL_CONTEXT_KEY)
            if controls is None:
                controls = _platform_control_of([instance], window)
        except PlatformHistoryUnavailable:
            if not self.context.get(_HISTORY_OPTIONAL_CONTEXT_KEY):
                raise
            # An empty timeline rather than the logs rows' stale one. The next read shows the error.
            data["state_timeline"] = []
            return data
        history = histories.get(instance.id)
        control = controls.get(instance.id)
        data["state_timeline"] = self._platform_state_timeline(instance, history, control, runtime.state, window)
        # With no platform check in the window, the logs row is the newest check anyone made.
        if history is not None:
            data["last_checked_at"] = self.fields["last_checked_at"].to_representation(history.last_checked_at)
            data["last_error_message"] = history.last_error_message
        return data

    class Meta:
        model = LogsAlertConfiguration
        list_serializer_class = LogsAlertConfigurationListSerializer
        fields = [
            "id",
            "name",
            "enabled",
            "filters",
            "threshold_count",
            "threshold_operator",
            "window_minutes",
            "check_interval_minutes",
            "state",
            "evaluation_periods",
            "datapoints_to_alarm",
            "cooldown_minutes",
            "schedule_restriction",
            "snooze_until",
            "next_check_at",
            "last_notified_at",
            "last_checked_at",
            "consecutive_failures",
            "last_error_message",
            "state_timeline",
            "destination_types",
            "grouping",
            "labels",
            "annotations",
            "send_resolved",
            "managed_via",
            "platform_owned",
            "first_enabled_at",
            "created_at",
            "created_by",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "check_interval_minutes",
            "state",
            "next_check_at",
            "last_notified_at",
            "last_checked_at",
            "consecutive_failures",
            "last_error_message",
            "state_timeline",
            "destination_types",
            "platform_owned",
            "first_enabled_at",
            "created_at",
            "created_by",
            "updated_at",
        ]

    @extend_schema_field(serializers.DictField(child=serializers.DateTimeField()))
    def get_managed_via(self, obj: LogsAlertConfiguration) -> dict[str, str]:
        # `to_representation` fills it from the platform for an alert the platform owns.
        return {}

    def _require_pipeline_log_access(self, filters: dict) -> None:
        request = self.context.get("request")
        require_pipeline_log_access(
            # The project the alert is saved in, which a token in the request body can make differ from get_team().
            team_id=self.instance.team_id if self.instance is not None else self.context["team_id"],
            user=request.user if request is not None else None,
            filters=filters,
        )

    def _changes_reads_or_recipients(self, attrs: dict, stored: Mapping[str, Any] | None) -> bool:
        if stored is None or self.instance is None:
            return True
        runtime = None
        for name, value in attrs.items():
            if name in _NAME_AND_PAUSE_FIELDS:
                continue
            if name in _PLATFORM_RUNTIME_FIELDS:
                # These live on the platform row. Compare both as the API shows them, since a client can leave
                # out a setting that has a default.
                runtime = runtime or _platform_runtime_of([self.instance]).get(self.instance.id)
                stored_runtime = (
                    self.fields[name].to_representation(getattr(runtime, name))
                    if runtime is not None
                    else _PLATFORM_RUNTIME_FIELDS[name]
                )
                sent = self.fields[name].to_representation(value) if value is not None else None
                if (sent or None) != (stored_runtime or None):
                    return True
            elif not _same_value(value, stored.get(name)):
                return True
        return False

    def _starts_reading(self, attrs: dict, stored: Mapping[str, Any] | None) -> bool:
        if stored is None:
            return True
        enabling = attrs.get("enabled", stored["enabled"]) and not stored["enabled"]
        return enabling or self._ends_snooze_early(attrs, stored) or self._changes_reads_or_recipients(attrs, stored)

    @staticmethod
    def _ends_snooze_early(attrs: dict, stored: Mapping[str, Any]) -> bool:
        # Ending a snooze early restarts the checks, like turning the alert on.
        if "snooze_until" not in attrs:
            return False
        snoozed_until = stored.get("snooze_until")
        if snoozed_until is None or snoozed_until <= timezone.now():
            # Clearing sets the alert to not firing even with no snooze to end, which restarts a broken alert.
            return attrs["snooze_until"] is None and stored.get("state") == LogsAlertConfiguration.State.BROKEN
        return attrs["snooze_until"] is None or attrs["snooze_until"] < snoozed_until

    def _require_access_to_locked(self, attrs: dict, locked: Mapping[str, Any]) -> None:
        # validate() decided from a snapshot taken before the lock, which a concurrent edit can have moved.
        if self._starts_reading(attrs, locked):
            self._require_pipeline_log_access(attrs.get("filters", locked["filters"] or {}))
            self._require_pipeline_log_access(locked["filters"] or {})

    def validate(self, attrs: dict) -> dict:
        filters = attrs.get("filters", getattr(self.instance, "filters", None) or {})

        if self.instance is not None:
            effective_enabled = attrs.get("enabled", self.instance.enabled)
        else:
            effective_enabled = attrs.get("enabled", True)

        # Drafts (enabled=false, no filters) are allowed; otherwise filter shape is required.
        if effective_enabled or filters:
            _validate_filters(filters)
        # The threshold counts as reading, because moving it and watching the state shows the hidden counts.
        self._reading_attrs = dict(attrs)
        stored = (
            None
            if self.instance is None
            else {name: getattr(self.instance, name, None) for name in {*attrs, "enabled", "filters", "state"}}
        )
        if self._starts_reading(attrs, stored):
            self._require_pipeline_log_access(filters)
            if self.instance is not None:
                self._require_pipeline_log_access(self.instance.filters or {})

        window = attrs.get("window_minutes", getattr(self.instance, "window_minutes", None))
        if window is not None and window not in ALLOWED_WINDOW_MINUTES:
            raise ValidationError({"window_minutes": f"Must be one of {sorted(ALLOWED_WINDOW_MINUTES)}."})

        evaluation_periods = attrs.get("evaluation_periods", getattr(self.instance, "evaluation_periods", 1))
        datapoints_to_alarm = attrs.get("datapoints_to_alarm", getattr(self.instance, "datapoints_to_alarm", 1))
        if datapoints_to_alarm > evaluation_periods:
            raise ValidationError(
                {
                    "datapoints_to_alarm": f"Cannot exceed evaluation_periods ({datapoints_to_alarm} > {evaluation_periods})."
                }
            )

        snooze_until = attrs.get("snooze_until")
        if snooze_until is not None and snooze_until <= datetime.now(UTC):
            raise ValidationError({"snooze_until": "Must be a future datetime."})

        if "schedule_restriction" in attrs:
            try:
                attrs["schedule_restriction"] = validate_and_normalize_schedule_restriction(
                    attrs["schedule_restriction"]
                )
            except ValueError as e:
                raise ValidationError({"schedule_restriction": str(e)}) from e

        grouping: Grouping | None = attrs.get("grouping")
        if grouping is not None and grouping.mode != GroupingMode.SINGLE and not self._may_group(grouping):
            raise ValidationError({"grouping": GROUPING_NOT_ENABLED})

        return attrs

    def _may_group(self, grouping: Grouping) -> bool:
        team = self.context["get_team"]()
        if posthog_feature_flag_enabled(
            LOGS_ALERTS_GROUPING_FLAG,
            str(cast(User, self.context["request"].user).distinct_id),
            organization_id=team.organization_id,
            team_id=team.id,
        ):
            return True
        # An alert that already groups keeps its keys with the flag off, so it can still change its
        # group limit or be ungrouped.
        runtime = _platform_runtime_of([self.instance]).get(self.instance.id) if self.instance else None
        return runtime is not None and runtime.grouping.splits_like(grouping)

    def update(self, instance: LogsAlertConfiguration, validated_data: dict) -> LogsAlertConfiguration:
        if "name" in validated_data and not validated_data.get("name", "").strip():
            validated_data["name"] = "Untitled alert"

        snooze_data = validated_data.pop("snooze_until", _SENTINEL)
        grouping: Grouping | None = validated_data.pop("grouping", None)
        labels: dict[str, str] | None = validated_data.pop("labels", None)
        annotations: dict[str, str] | None = validated_data.pop("annotations", None)
        send_resolved: bool | None = validated_data.pop("send_resolved", None)
        if instance.platform_owned:
            return self._update_native(
                instance,
                validated_data,
                grouping=grouping,
                labels=labels,
                annotations=annotations,
                send_resolved=send_resolved,
                snooze_data=snooze_data,
            )
        _write_platform_edit(
            lambda: refuse_platform_only_settings(
                grouping=grouping, labels=labels, annotations=annotations, send_resolved=send_resolved
            )
        )

        threshold_or_filter_fields = {
            "threshold_count",
            "threshold_operator",
            "filters",
            "datapoints_to_alarm",
            "evaluation_periods",
        }

        threshold_changed = _any_field_changed(instance, validated_data, threshold_or_filter_fields)
        window_changed = _any_field_changed(instance, validated_data, {"window_minutes"})
        schedule_restriction_changed = _any_field_changed(instance, validated_data, {"schedule_restriction"})

        enabled_change: bool | None = None
        if "enabled" in validated_data and validated_data["enabled"] != instance.enabled:
            enabled_change = validated_data["enabled"]

        # Wrap the state-machine transition + LogsAlertEvent insert + super().save in one
        # transaction so a save failure can't orphan an audit row (or vice versa). Matches
        # the atomic guarantee the reset viewset action already provides.
        with transaction.atomic():
            # Resolve the state-machine transition in priority order: enable/disable wins over
            # snooze, which wins over threshold/filter changes. Window-only edits don't touch
            # state at all. All transitions return an Outcome; apply_outcome is the single
            # place that actually writes to `state`/`consecutive_failures`.
            snapshot = instance.to_snapshot()
            state_before = instance.state
            close_reason: IncidentCloseReason | None = None
            if enabled_change is True:
                if instance.first_enabled_at is None:
                    instance.first_enabled_at = timezone.now()
                    if "first_enabled_at" not in validated_data:
                        validated_data["first_enabled_at"] = instance.first_enabled_at
                apply_outcome(instance, apply_enable(snapshot), kind=LogsAlertEvent.Kind.ENABLE)
            elif enabled_change is False:
                apply_outcome(instance, apply_disable(snapshot), kind=LogsAlertEvent.Kind.DISABLE)
                close_reason = IncidentCloseReason.DISABLED
            elif snooze_data is not _SENTINEL:
                if snooze_data is None:
                    apply_outcome(instance, apply_unsnooze(snapshot), kind=LogsAlertEvent.Kind.UNSNOOZE)
                else:
                    apply_outcome(instance, apply_snooze(snapshot), kind=LogsAlertEvent.Kind.SNOOZE)
                    close_reason = IncidentCloseReason.SNOOZED
            elif threshold_changed:
                apply_outcome(instance, apply_threshold_change(snapshot), kind=LogsAlertEvent.Kind.THRESHOLD_CHANGE)
                close_reason = IncidentCloseReason.CONFIG_CHANGED
            # The edge check inside decides whether a close goes out, so a new branch above that forgets
            # its reason still closes the incident.
            close_incident_on_commit(
                team_id=instance.team_id,
                alert_id=str(instance.id),
                state_before=state_before,
                state_after=instance.state,
                reason=close_reason or IncidentCloseReason.CONFIG_CHANGED,
            )

            # snooze_until is a timestamp column, not a state — carry it alongside the state
            # transition so the serializer's single save persists both.
            if snooze_data is not _SENTINEL:
                instance.snooze_until = snooze_data

            if (
                threshold_changed
                or window_changed
                or schedule_restriction_changed
                or (enabled_change is True and instance.schedule_restriction)
            ):
                next_schedule_restriction = validated_data.get("schedule_restriction", instance.schedule_restriction)
                if next_schedule_restriction:
                    validated_data["next_check_at"] = next_allowed_check_at(
                        datetime.now(UTC),
                        team_timezone=instance.team.timezone,
                        schedule_restriction=next_schedule_restriction,
                    )
                else:
                    instance.clear_next_check()

            return super().update(instance, validated_data)

    def _update_native(
        self,
        instance: LogsAlertConfiguration,
        validated_data: dict,
        *,
        grouping: Grouping | None,
        labels: dict[str, str] | None,
        annotations: dict[str, str] | None,
        send_resolved: bool | None,
        snooze_data: object,
    ) -> LogsAlertConfiguration:
        snooze_changed = snooze_data is not _SENTINEL
        updated = _write_platform_edit(
            lambda: update_native(
                team_id=instance.team_id,
                alert_id=instance.id,
                changes=validated_data,
                grouping=grouping,
                labels=labels,
                annotations=annotations,
                send_resolved=send_resolved,
                snooze_until=cast(datetime | None, snooze_data) if snooze_changed else None,
                snooze_changed=snooze_changed,
                authorize_locked=partial(self._require_access_to_locked, self._reading_attrs),
            )
        )
        if updated is None:
            raise NotFound()
        return _platform_alert(updated, team_id=instance.team_id, row=None if instance.has_no_logs_row else instance)

    def create(self, validated_data: dict) -> LogsAlertConfiguration:
        validated_data["team_id"] = self.context["team_id"]
        validated_data["created_by"] = self.context["request"].user

        if not validated_data.get("name", "").strip():
            validated_data["name"] = "Untitled alert"

        if validated_data.get("enabled", True):
            validated_data["first_enabled_at"] = timezone.now()
        grouping: Grouping | None = validated_data.pop("grouping", None)
        labels: dict[str, str] | None = validated_data.pop("labels", None)
        annotations: dict[str, str] | None = validated_data.pop("annotations", None)
        send_resolved: bool | None = validated_data.pop("send_resolved", None)
        if creates_native_alert(validated_data["team_id"]):
            return _write_platform_edit(
                lambda: _create_native_alert(validated_data, grouping, labels, annotations, send_resolved)
            )

        with transaction.atomic():
            try:
                claim_alert_slot(validated_data["team_id"])
            except AlertLimitReached as error:
                raise ValidationError(str(error)) from error
            if schedule_restriction := validated_data.get("schedule_restriction"):
                validated_data["next_check_at"] = first_check_at(validated_data["team_id"], schedule_restriction)
            created = super().create(validated_data)
            # Raised inside the transaction, so a grouping, labels or annotations the alert cannot take leave no
            # alert behind.
            if _write_platform_edit(
                lambda: on_created(
                    team_id=created.team_id,
                    alert_id=created.id,
                    at=timezone.now(),
                    grouping=grouping,
                    labels=labels,
                    annotations=annotations,
                    send_resolved=send_resolved,
                )
            ):
                created.refresh_from_db(fields=["owner", "owner_changed_at"])
            return created


def _create_native_alert(
    validated_data: dict,
    grouping: Grouping | None,
    labels: dict[str, str] | None,
    annotations: dict[str, str] | None,
    send_resolved: bool | None,
) -> LogsAlertConfiguration:
    team_id = validated_data["team_id"]
    snooze_until = validated_data.get("snooze_until")
    # Settings only: the creator travels as an id, and the team as the call's own argument.
    fields = {name: value for name, value in validated_data.items() if name not in ("team_id", "created_by")}
    # One transaction, so no check sees the alert before its snooze holds.
    with transaction.atomic():
        try:
            created = create_native(
                team_id=team_id,
                fields=fields,
                grouping=grouping,
                labels=labels,
                annotations=annotations,
                send_resolved=send_resolved,
                created_by_id=validated_data["created_by"].id,
            )
        except PlatformAlertCreateRefused as error:
            raise ValidationError(str(error)) from error
        if snooze_until is not None:
            created = (
                update_native(
                    team_id=team_id,
                    alert_id=created.id,
                    changes={},
                    grouping=None,
                    labels=None,
                    annotations=None,
                    send_resolved=None,
                    snooze_until=snooze_until,
                    snooze_changed=True,
                )
                or created
            )
    return _platform_alert(created, team_id=team_id)


def _write_platform_edit[T](write: Callable[[], T]) -> T:
    try:
        return write()
    except InvalidPlatformAlertEdit as error:
        raise ValidationError({error.field_name: str(error)}) from error


def _validate_filters(filters: dict) -> None:
    """Cross-field requirement that at least one filter is present.

    Per-field shape validation is handled by `LogsAlertFiltersField`, which runs
    `LogsAlertFilters.model_validate` on the raw input — by the time this helper
    runs, `filters` is a structurally valid `LogsAlertFilters` dict.
    """
    if not isinstance(filters, dict):
        raise ValidationError({"filters": "Must be a JSON object."})
    if not has_any_filter(filters):
        raise ValidationError(
            {"filters": "At least one filter is required (severityLevels, serviceNames, or filterGroup)."}
        )


class LogsAlertConfigurationDetailSerializer(LogsAlertConfigurationSerializer):
    """One alert, with the destinations attached to it. The list endpoint leaves them out:
    reading a destination pulls its stored inputs, which run to several KB per row."""

    destinations = serializers.SerializerMethodField(
        help_text=(
            "This alert's notification destinations, one entry per destination. Each carries the "
            "HogFunction IDs that delete it as a group, and its configuration with credential-bearing "
            "URL components removed."
        ),
    )

    class Meta(LogsAlertConfigurationSerializer.Meta):
        fields = [*LogsAlertConfigurationSerializer.Meta.fields, "destinations"]
        read_only_fields = [*LogsAlertConfigurationSerializer.Meta.read_only_fields, "destinations"]

    @extend_schema_field(LogsAlertDestinationConfigSerializer(many=True))
    def get_destinations(self, obj: LogsAlertConfiguration) -> list[dict[str, Any]]:
        destinations = list_source_destinations(
            team_id=obj.team_id,
            public_id=obj.id,
            hog_function_groups=list_alert_destination_groups(
                team_id=obj.team_id, alert_id=str(obj.id), allowed_event_ids=LOGS_ALERT_EVENT_IDS
            ),
        )
        customized = customized_alert_destination_ids(
            team_id=obj.team_id, alert_id=str(obj.id), allowed_event_ids=LOGS_ALERT_EVENT_IDS
        )
        return [
            {
                "id": destination.destination_id,
                "hog_function_ids": list(destination.hog_function_ids or destination.retired_hog_function_ids),
                "enabled": destination.enabled,
                "message_customized": not customized.isdisjoint(destination.hog_function_ids),
                # Field-wide, because a row-only destination's stored config is not read through its type.
                **redact_platform_destination_data(redact_destination_data(destination.data)),
            }
            for destination in destinations
        ]


class LogsAlertEventSerializer(serializers.ModelSerializer):
    threshold_breached = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text="Whether the check crossed the threshold. Null when the check's count is hidden from you.",
    )

    class Meta:
        model = LogsAlertEvent
        fields = [
            "id",
            "created_at",
            "kind",
            "state_before",
            "state_after",
            "threshold_breached",
            "result_count",
            "error_message",
            "query_duration_ms",
        ]
        read_only_fields = fields


class LogsAlertSimulateBucketSerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField(help_text="Bucket start timestamp.")
    count = serializers.IntegerField(help_text="Number of matching logs in this bucket.")
    threshold_breached = serializers.BooleanField(help_text="Whether the count crossed the threshold in this bucket.")
    state = serializers.CharField(help_text="Alert state after evaluating this bucket.")
    notification = serializers.CharField(help_text="Notification action: none, fire, or resolve.")
    reason = serializers.CharField(help_text="Human-readable explanation of the state transition.")


class LogsAlertSimulateRequestSerializer(serializers.Serializer):
    filters = LogsAlertFiltersField(help_text="Filter criteria — same format as LogsAlertConfiguration.filters.")
    threshold_count = serializers.IntegerField(
        min_value=0,
        help_text="Threshold count to evaluate against.",
    )
    threshold_operator = serializers.ChoiceField(
        choices=LogsAlertConfiguration.ThresholdOperator.choices,
        help_text="Whether the alert fires when the count is above or below the threshold.",
    )
    window_minutes = serializers.IntegerField(
        help_text="Window size in minutes — determines bucket interval.",
    )
    check_interval_minutes = serializers.IntegerField(
        default=DEFAULT_CHECK_INTERVAL_MINUTES,
        min_value=1,
        max_value=max(ALLOWED_WINDOW_MINUTES),
        help_text="How often the alert is evaluated, in minutes.",
    )
    evaluation_periods = serializers.IntegerField(
        default=1,
        min_value=1,
        max_value=MAX_EVALUATION_PERIODS,
        help_text="Total check periods in the N-of-M evaluation window (M).",
    )
    datapoints_to_alarm = serializers.IntegerField(
        default=1,
        min_value=1,
        max_value=MAX_EVALUATION_PERIODS,
        help_text="How many periods must breach to fire (N in N-of-M).",
    )
    cooldown_minutes = serializers.IntegerField(
        default=0,
        min_value=0,
        help_text="Minimum minutes between notifications. A fire or resolve notification inside the cooldown is skipped. 0 means no minimum.",
    )
    date_from = serializers.CharField(
        help_text="Relative date string for how far back to simulate (e.g. '-24h', '-7d', '-30d').",
    )

    def validate_filters(self, value: dict) -> dict:
        _validate_filters(value)
        return value

    def validate_date_from(self, value: str) -> str:
        try:
            parsed = relative_date_parse(value, ZoneInfo("UTC"))
        except Exception:
            raise ValidationError("Invalid date_from value.")
        min_allowed = datetime.now(UTC) - dt.timedelta(days=MAX_SIMULATE_LOOKBACK_DAYS)
        if parsed < min_allowed:
            raise ValidationError(f"date_from cannot be more than {MAX_SIMULATE_LOOKBACK_DAYS} days in the past.")
        return value

    def validate_window_minutes(self, value: int) -> int:
        if value not in ALLOWED_WINDOW_MINUTES:
            raise ValidationError(f"Must be one of {sorted(ALLOWED_WINDOW_MINUTES)}.")
        return value

    def validate(self, attrs: dict) -> dict:
        if attrs.get("datapoints_to_alarm", 1) > attrs.get("evaluation_periods", 1):
            raise ValidationError({"datapoints_to_alarm": "Cannot exceed evaluation_periods."})
        if attrs["check_interval_minutes"] > attrs["window_minutes"]:
            raise ValidationError({"check_interval_minutes": "Cannot exceed window_minutes."})
        return attrs


class LogsAlertSimulateResponseSerializer(serializers.Serializer):
    buckets = LogsAlertSimulateBucketSerializer(
        many=True, help_text="Time-bucketed counts with full state machine evaluation."
    )
    fire_count = serializers.IntegerField(help_text="Number of times the alert would have sent a fire notification.")
    resolve_count = serializers.IntegerField(
        help_text="Number of times the alert would have sent a resolve notification."
    )
    total_buckets = serializers.IntegerField(help_text="Total number of buckets in the simulation window.")
    threshold_count = serializers.IntegerField(help_text="Threshold count used for evaluation.")
    threshold_operator = serializers.CharField(help_text="Threshold operator used for evaluation.")


class LogsAlertCreateDestinationSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=LOGS_DESTINATION_TYPES, help_text="Notification destination type.")
    slack_workspace_id = serializers.IntegerField(
        required=False, help_text="Integration ID for the Slack workspace. Required when type=slack."
    )
    slack_channel_id = serializers.CharField(required=False, help_text="Slack channel ID. Required when type=slack.")
    slack_channel_name = serializers.CharField(
        required=False, allow_blank=True, help_text="Human-readable channel name for display."
    )
    webhook_url = serializers.URLField(
        required=False,
        help_text="HTTPS endpoint to post to. Required for webhook and teams.",
    )
    pagerduty_routing_key = serializers.CharField(
        required=False,
        trim_whitespace=True,
        help_text="Integration key of a PagerDuty Events API v2 integration. Required when type=pagerduty.",
    )
    pagerduty_severity = serializers.ChoiceField(
        choices=[choice.value for choice in PagerDutySeverity],
        required=False,
        default=PagerDutySeverity.CRITICAL.value,
        help_text="Severity PagerDuty records on the incident. Used when type=pagerduty.",
    )
    pagerduty_region = serializers.ChoiceField(
        choices=[choice.value for choice in PagerDutyRegion],
        required=False,
        default=PagerDutyRegion.US.value,
        help_text="PagerDuty service region of the account. Used when type=pagerduty.",
    )

    def validate(self, attrs: dict) -> dict:
        data = cast(AlertDestinationData, attrs)
        data["type"] = DestinationType(attrs["type"])
        try:
            validate_destination_data(data, allowed_destination_types=LOGS_DESTINATION_TYPES)
        except AlertDestinationValidationError as error:
            if error.field:
                raise ValidationError({error.field: error.message})
            raise ValidationError(error.message)
        return attrs


class LogsAlertDeleteDestinationSerializer(serializers.Serializer):
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        help_text="HogFunction IDs to delete as one atomic destination group.",
    )
    destination_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="Destination IDs, from `destinations[].id`, to delete with their HogFunctions.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs["hog_function_ids"] and not attrs["destination_ids"]:
            raise ValidationError("Name the destination by `hog_function_ids` or `destination_ids`.")
        return attrs


class LogsAlertCustomizeDestinationSerializer(serializers.Serializer):
    destination_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text="The destination's `destinations[].id`. Use it for a destination with no HogFunctions.",
    )
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="The destination's `destinations[].hog_function_ids`, for a destination that has HogFunctions.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["destination_id"] is None and not attrs["hog_function_ids"]:
            raise ValidationError("Name the destination by `destination_id` or `hog_function_ids`.")
        return attrs


class LogsAlertResetDestinationSerializer(serializers.Serializer):
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="Every HogFunction of the customized destination, from `destinations[].hog_function_ids`.",
    )


class LogsAlertResetDestinationResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="The destination's new ID on the alerts platform, which now sends it.")


MAX_DESTINATION_SENDS: Final = 20


class LogsAlertDestinationSendsQuerySerializer(serializers.Serializer):
    hog_function_ids = RepeatedOrCommaSeparatedListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="HogFunction IDs of one destination group. IDs that are not this alert's are ignored.",
    )


class LogsAlertDestinationSendSerializer(serializers.Serializer):
    hog_function_id = serializers.CharField(
        source="destination_id",
        help_text="The HogFunction the message was sent for. It names the lifecycle event that was sent.",
    )
    sent_at = serializers.DateTimeField(help_text="When the send started.")
    path = serializers.ChoiceField(
        choices=DeliveryPath.choices,
        help_text=(
            "Which delivery path sent it. `native` is the stock message sent by the alerts platform. "
            "`hog_function` is the destination's HogFunction."
        ),
    )
    succeeded = serializers.BooleanField(help_text="Whether the destination accepted the message.")
    error = serializers.CharField(
        allow_null=True,
        help_text=(
            "Why a `native` send failed. Null when it succeeded, and for a `hog_function` send, "
            "whose reason is in the HogFunction's own logs."
        ),
    )


def _build_reason(
    prev_state: AlertState,
    outcome: AlertCheckOutcome,
    window_count: int,
    threshold: int,
    is_above: bool,
    breached: bool,
    recent_window: tuple[bool, ...],
    n: int,
    m: int,
    cooldown_suppressed: bool,
) -> str:
    """Build a human-readable explanation of what happened at this check."""
    op = ">" if is_above else "<"
    count_desc = (
        f"{window_count} {op} {threshold}" if breached else f"{window_count} {'≤' if is_above else '≥'} {threshold}"
    )
    is_n_of_m = not (n == 1 and m == 1)

    if prev_state == AlertState.NOT_FIRING:
        if outcome.new_state == AlertState.FIRING:
            if is_n_of_m:
                breach_count = sum(1 for b in recent_window if b)
                return f"{count_desc}, {breach_count} of last {len(recent_window)} checks breached (need {n} of {m}) — fired"
            return f"{count_desc} — fired"
        if breached and is_n_of_m:
            breach_count = sum(1 for b in recent_window if b)
            return (
                f"{count_desc}, {breach_count} of last {len(recent_window)} checks breached (need {n} of {m}) — waiting"
            )
        return f"{count_desc} — OK"

    if prev_state in (AlertState.FIRING, AlertState.PENDING_RESOLVE):
        if outcome.new_state == AlertState.NOT_FIRING:
            if cooldown_suppressed:
                return f"{count_desc} — resolved (notification suppressed by cooldown)"
            return f"{count_desc} — resolved"
        if outcome.new_state == AlertState.FIRING and breached:
            if cooldown_suppressed:
                return f"{count_desc} — still firing (notification suppressed by cooldown)"
            return f"{count_desc} — still firing"

    return f"{count_desc}"


def _fill_empty_buckets(
    sparse: list[BucketedCount],
    date_from: datetime,
    date_to: datetime,
    interval_minutes: int,
) -> list[BucketedCount]:
    """Fill gaps in sparse bucketed results with zero-count entries.

    ClickHouse GROUP BY only returns buckets that have data. The state machine
    needs to evaluate every check interval to correctly apply N-of-M and cooldown.
    """
    if interval_minutes <= 0:
        return sparse

    expected_buckets = int((date_to - date_from).total_seconds() / (interval_minutes * 60)) + 1
    if expected_buckets > MAX_SIMULATE_BUCKETS:
        raise ValidationError(
            f"Simulation would produce {expected_buckets} buckets (max {MAX_SIMULATE_BUCKETS}). "
            "Use a shorter date range or larger window."
        )

    # ClickHouse returns naive datetimes; normalize to UTC for both lookup and output
    existing = {
        (b.timestamp.replace(tzinfo=UTC) if b.timestamp.tzinfo is None else b.timestamp): BucketedCount(
            timestamp=b.timestamp.replace(tzinfo=UTC) if b.timestamp.tzinfo is None else b.timestamp,
            count=b.count,
        )
        for b in sparse
    }
    interval = dt.timedelta(minutes=interval_minutes)

    # Align date_from to the bucket boundary
    epoch = datetime(2000, 1, 1, tzinfo=UTC)
    seconds = int((date_from - epoch).total_seconds())
    interval_seconds = interval_minutes * 60
    aligned_seconds = (seconds // interval_seconds) * interval_seconds
    cursor = epoch + dt.timedelta(seconds=aligned_seconds)

    result: list[BucketedCount] = []
    while cursor <= date_to:
        if cursor in existing:
            result.append(existing[cursor])
        elif cursor >= date_from:
            result.append(BucketedCount(timestamp=cursor, count=0))
        cursor += interval
    return result


@frozen
class _EventWindow(Sequence[LogsAlertEvent]):
    """The newest rows of a history merged from two sources, sized as the whole history.

    `LimitOffsetPagination` pages it as it pages a list: it takes its length, then slices one page.
    It holds only the rows up to the end of the page the request asked for.
    """

    newest: Sequence[LogsAlertEvent]
    total: int
    # The checks on record as having read no pipeline logs.
    app_log_checks: frozenset[UUID] = frozenset()

    def __len__(self) -> int:
        return self.total

    @overload
    def __getitem__(self, index: int) -> LogsAlertEvent: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[LogsAlertEvent]: ...

    def __getitem__(self, index: int | slice) -> LogsAlertEvent | Sequence[LogsAlertEvent]:
        return self.newest[index]


def _with_platform_history(
    alert: LogsAlertConfiguration, events: QuerySet[LogsAlertEvent], *, kind: str | None, rows_needed: int
) -> QuerySet[LogsAlertEvent] | _EventWindow:
    """`events` with the platform's checks in place of the shadow ones, and its control-plane changes
    in place of the logs ones, newest first.

    A logs check row written after the cutover is the shadow evaluation, so it is left out. The
    logs API still writes a control-plane row for an alert with a logs row, so from the platform's
    oldest kept change on, a logs row of a kind the platform records is a second copy of one of its
    rows and is left out. Older logs rows are the only record of those changes, so they stay.
    `rows_needed` is the end of the requested page, because a merged page needs that many rows
    from each source.

    Returns `events` unchanged for an alert the logs stack owns. Raises `PlatformHistoryUnavailable`
    when ClickHouse fails.
    """
    if not alert.platform_owned:
        return events
    cutover_at = alert.owner_changed_at
    reads_checks = cutover_at is not None and kind in (None, LogsAlertEvent.Kind.CHECK)
    reads_changes = kind is None or kind in PLATFORM_CONTROL_KINDS
    if not reads_checks and not reads_changes:
        return events
    logs_events = events
    if reads_checks:
        logs_events = logs_events.exclude(kind=LogsAlertEvent.Kind.CHECK, created_at__gte=cutover_at)
    # The platform holds a check from before the cutover only as a copy of a logs row, so the copies
    # are read once the logs rows are gone, as for handbacks.
    copies_before = (
        reads_checks and not events.filter(kind=LogsAlertEvent.Kind.CHECK, created_at__lt=cutover_at).exists()
    )
    checks = (
        _read_platform_history(
            lambda: platform_check_rows(
                team_id=alert.team_id,
                alert_id=alert.id,
                since=cutover_at,
                limit=rows_needed,
                copies_before=copies_before,
            )
        )
        if reads_checks and cutover_at is not None
        else None
    )
    control_kinds = PLATFORM_CONTROL_KINDS if kind is None else {kind}
    # The platform holds a handback only as a copy of a logs row, so while the logs rows remain they
    # are shown and the copies are not. Hiding them by time instead would hide a handback not yet copied.
    if LogsAlertEvent.Kind.HANDBACK in control_kinds and events.filter(kind=LogsAlertEvent.Kind.HANDBACK).exists():
        control_kinds = control_kinds - {LogsAlertEvent.Kind.HANDBACK}
    changes = (
        _read_platform_history(
            lambda: platform_control_rows(
                team_id=alert.team_id, alert_id=alert.id, kinds=control_kinds, limit=rows_needed
            )
        )
        if reads_changes
        else None
    )
    if (reads_checks and checks is None) or (reads_changes and changes is None):
        return events
    if changes is not None and changes.oldest_at is not None:
        logs_events = logs_events.exclude(kind__in=_PLATFORM_RECORDED_KINDS, created_at__gte=changes.oldest_at)
    # The viewset adds the same tie-break to a queryset it pages, which this merge bypasses.
    logs_events = stable_queryset_ordering(logs_events)
    merged: list[LogsAlertEvent] = [*logs_events[:rows_needed]]
    total = logs_events.count()
    app_log_checks: frozenset[UUID] = frozenset()
    if checks is not None:
        merged.extend(_as_logs_event(alert, row) for row in checks.rows)
        total += checks.total
        app_log_checks = frozenset(row.id for row in checks.rows if not row.read_pipeline_logs)
    if changes is not None:
        merged.extend(_control_as_logs_event(alert, row) for row in changes.rows)
        total += changes.total
    merged.sort(key=lambda event: event.created_at, reverse=True)
    return _EventWindow(newest=merged[:rows_needed], total=total, app_log_checks=app_log_checks)


def _as_logs_event(alert: LogsAlertConfiguration, row: PlatformCheckRow) -> LogsAlertEvent:
    """An unsaved row in the shape `LogsAlertEventSerializer` reads."""
    return LogsAlertEvent(
        id=row.id,
        alert=alert,
        kind=LogsAlertEvent.Kind.CHECK,
        created_at=row.created_at,
        state_before=row.state_before,
        state_after=row.state_after,
        threshold_breached=row.threshold_breached,
        result_count=row.result_count,
        error_message=row.error_message,
        query_duration_ms=row.query_duration_ms,
    )


def _control_as_logs_event(alert: LogsAlertConfiguration, row: PlatformControlRow) -> LogsAlertEvent:
    """An unsaved row in the shape `LogsAlertEventSerializer` reads."""
    return LogsAlertEvent(
        id=row.id,
        alert=alert,
        kind=row.kind,
        created_at=row.created_at,
        state_before=row.state_before,
        state_after=row.state_after,
        threshold_breached=False,
    )


@extend_schema_view(list=extend_schema(parameters=[LogsAlertListQuerySerializer]))
class LogsAlertViewSet(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    scope_object = "logs"
    queryset = LogsAlertConfiguration.objects.all().order_by("-created_at")
    serializer_class = LogsAlertConfigurationSerializer
    lookup_field = "id"

    def finalize_response(self, request: Request, response: Response, *args: Any, **kwargs: Any) -> Response:
        response = super().finalize_response(request, response, *args, **kwargs)
        # A failed request may have no team to resolve, such as an anonymous `@current` request.
        if not status.is_success(response.status_code):
            return response
        alert_id = str(response.data["id"]) if isinstance(response.data, dict) and "id" in response.data else None
        event_source = get_event_source(request).value
        token_can_write = False
        # Only a read uses it. The response already succeeded, so a failed lookup drops the stamp
        # rather than failing a create or edit that Terraform would then retry.
        if alert_id is not None and event_source in _MANAGED_CLIENT_SOURCES and request.method in ("GET", "HEAD"):
            try:
                token_can_write = self._token_can_write(request, alert_id)
            except Exception as error:
                capture_exception(error, additional_properties={"team_id": self.team_id, "action": self.action})
        record_managed_request(
            team_id=self.team_id,
            action=self.action,
            status_code=response.status_code,
            alert_id=alert_id,
            event_source=event_source,
            method=request.method,
            managed_read_header=request.headers.get(MANAGED_READ_HEADER),
            token_can_write=token_can_write,
        )
        return response

    def _token_can_write(self, request: Request, alert_id: str) -> bool:
        # Session auth carries no scopes. A declarative client such as Terraform always sends a token.
        scopes = get_authenticator_scopes(request.successful_authenticator)
        if scopes is None:
            return False
        if "*" not in scopes and scopes_missing_after_legacy_fallback(
            request, self, scopes, [f"{self.scope_object}:write"]
        ):
            return False
        # A token's scopes do not limit what its user may do, and a user restricted to viewer can still
        # create a key with write scopes. Access control refuses that user's writes, so require edit
        # access to this alert, which an editor grant on the alert itself also gives.
        return authorization.check(
            resource=AuthorizationResource(type=ResourceType(self.scope_object), id=alert_id, project_id=self.team_id),
            action=AuthorizationAction.EDIT,
        )

    def get_serializer_class(self) -> type[LogsAlertConfigurationSerializer]:
        # Only a single-alert read carries the destinations. Every other action would pay
        # for their stored inputs without a caller that wants them.
        if self.action == "retrieve":
            return LogsAlertConfigurationDetailSerializer
        return LogsAlertConfigurationSerializer

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        # Correlated subquery so list/retrieve can surface `last_error_message` in a
        # single round-trip instead of one extra query per alert.
        latest_error = (
            LogsAlertEvent.objects.filter(
                alert=OuterRef("pk"),
                kind=LogsAlertEvent.Kind.CHECK,
                error_message__isnull=False,
            )
            .order_by("-created_at")
            .values("error_message")[:1]
        )
        # Anchor the prefetch window and the serializer's window to the same instant so
        # they can't drift mid-request. Use a precise `now - 24h` (no hour quantization)
        # — the frontend maps event timestamps to x-coordinates directly.
        self._state_timeline_window = _state_timeline_window_bounds()
        window_start, _ = self._state_timeline_window
        # Scope by team so Postgres can use the team index on the alert FK join — without
        # it the prefetch scans every team's events.
        timeline_events = (
            LogsAlertEvent.objects.filter(alert__team_id=self.team_id, created_at__gte=window_start)
            # alert_id is required — Prefetch groups events by FK after fetching; deferring
            # it triggers a lazy load per event (N+1).
            .only("alert_id", "kind", "created_at", "state_before", "state_after")
            .order_by("created_at")
        )
        # Latest ENABLE/DISABLE at-or-before window_start — lets the serializer seed
        # `enabled` correctly when the window has no toggle events.
        latest_pre_window_toggle = (
            LogsAlertEvent.objects.filter(
                alert=OuterRef("pk"),
                kind__in=(LogsAlertEvent.Kind.ENABLE, LogsAlertEvent.Kind.DISABLE),
                created_at__lt=window_start,
            )
            .order_by("-created_at")
            .values("kind")[:1]
        )
        return (
            queryset.filter(team_id=self.team_id)
            .annotate(
                _latest_error_message=Subquery(latest_error),
                _pre_window_toggle_kind=Subquery(latest_pre_window_toggle),
            )
            .prefetch_related(Prefetch("events", queryset=timeline_events, to_attr="_state_timeline_events"))
        )

    def get_serializer_context(self) -> dict:
        context = super().get_serializer_context()
        context["state_timeline_window"] = (
            getattr(self, "_state_timeline_window", None) or _state_timeline_window_bounds()
        )
        context[_HISTORY_OPTIONAL_CONTEXT_KEY] = self.action in _WRITE_ACTIONS
        return context

    @cached_property
    def _list_created_by(self) -> UUID | None:
        query = LogsAlertListQuerySerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        return query.validated_data.get("created_by")

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        # An alert with no logs row has no row in the queryset, so the page is merged here. Both kinds
        # page on their sort keys alone, and only the page's alerts are loaded.
        rows = self.filter_queryset(self.get_queryset())
        created_by = self._list_created_by
        # One read of the copies decides which side lists each alert, so an alert handed over or back
        # between two reads is listed once. A copy holds its row's creator and `created_at`.
        owned = owned_copy_alert_keys(self.team_id)
        owned_ids = {key.legacy_configuration_id for key in owned}
        if created_by is not None:
            creator_id = User.objects.filter(uuid=created_by).values_list("id", flat=True).first()
            owned = tuple(key for key in owned if creator_id is not None and key.created_by_id == creator_id)
        logs_owned = rows.exclude(id__in=owned_ids)
        if created_by is not None:
            logs_owned = logs_owned.filter(created_by__uuid=created_by)
        keys: list[tuple[datetime, UUID, bool]] = [
            *((created_at, alert_id, False) for created_at, alert_id in logs_owned.values_list("created_at", "id")),
            *((key.created_at, key.legacy_configuration_id, False) for key in owned),
            *(
                (created_at, alert_id, True)
                for created_at, alert_id in native_alert_keys(self.team_id, created_by_uuid=created_by)
            ),
        ]
        keys.sort(key=lambda key: (key[0], key[1]), reverse=True)
        page = self.paginate_queryset(keys)
        listed = keys if page is None else page
        loaded: dict[UUID, LogsAlertConfiguration] = {
            row.id: row for row in rows.filter(id__in=[alert_id for _, alert_id, native in listed if not native])
        }
        native_ids = [alert_id for _, alert_id, native in listed if native]
        copies_without_team_rows = [
            alert_id
            for _, alert_id, native in listed
            if not native and alert_id in owned_ids and alert_id not in loaded
        ]
        rows_on_other_teams = (
            set(LogsAlertConfiguration.objects.filter(id__in=copies_without_team_rows).values_list("id", flat=True))
            if copies_without_team_rows
            else set()
        )
        rowless_copy_ids = [alert_id for alert_id in copies_without_team_rows if alert_id not in rows_on_other_teams]
        for alert in _with_creators(
            [
                _platform_alert(view, team_id=self.team_id)
                for view in (
                    *native_alert_views(self.team_id, native_ids),
                    *owned_copy_views(self.team_id, rowless_copy_ids).values(),
                )
            ]
        ):
            loaded[alert.id] = alert
        # An alert deleted since its key was read drops out of the page rather than failing it.
        alerts = [loaded[alert_id] for _, alert_id, _ in listed if alert_id in loaded]
        data = self.get_serializer(alerts, many=True).data
        return Response(data) if page is None else self.get_paginated_response(data)

    def safely_get_object(self, queryset: QuerySet) -> LogsAlertConfiguration | None:
        return self._row_or_native(queryset, lock=False)

    def _get_locked_alert(self) -> LogsAlertConfiguration:
        alert = self._row_or_native(self.filter_queryset(self.get_queryset()).select_for_update(), lock=True)
        if alert is None:
            raise NotFound()
        self.check_object_permissions(self.request, alert)
        return alert

    def _require_pipeline_log_access(self, alert: LogsAlertConfiguration) -> None:
        # The logs row of an alert the platform owns keeps its old filters, and only the platform's copy is
        # locked against an edit through the platform API.
        filters = alert.filters
        if alert.platform_owned and (view := locked_alert_view(team_id=alert.team_id, alert_id=alert.id)):
            filters = LogsAlertConfiguration.from_platform_view(view, team_id=alert.team_id, now=timezone.now()).filters
        require_pipeline_log_access(team_id=alert.team_id, user=self.request.user, filters=filters or {})

    def _row_or_native(self, queryset: QuerySet, *, lock: bool) -> LogsAlertConfiguration | None:
        """The alert under the URL's id: its logs row, or the platform's alert with no logs row. With
        `lock`, call it inside a transaction."""
        try:
            alert_id = UUID(str(self.kwargs[self.lookup_url_kwarg or self.lookup_field]))
        except ValueError:
            return None
        row = queryset.filter(id=alert_id).first()
        if row is not None:
            return row
        view = native_alert_view(team_id=self.team_id, alert_id=alert_id, lock=lock)
        return None if view is None else _platform_alert(view, team_id=self.team_id)

    def update(self, request: Request, *args: object, **kwargs: Any) -> Response:
        partial = kwargs.pop("partial", False)
        with transaction.atomic():
            instance = self._get_locked_alert()
            if instance.platform_owned and not instance.has_no_logs_row:
                # The edit validates against the copy's settings, because the logs row keeps its old ones.
                (instance,) = _shown_from_copies([instance])
            serializer = self.get_serializer(instance, data=request.data, partial=partial)
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)

            prefetched_objects_cache = getattr(instance, "_prefetched_objects_cache", None)
            if prefetched_objects_cache:
                prefetched_objects_cache.clear()

        return Response(serializer.data)

    @extend_schema(
        request=LogsAlertCreateDestinationSerializer,
        responses={201: LogsAlertCreatedDestinationResponseSerializer},
        description=(
            "Create a notification destination for this alert. The returned `id` identifies the destination; "
            "delete it by passing that `id` in `destination_ids`. The alerts platform sends the destination's "
            "message itself, so `hog_function_ids` is empty until someone customizes the message. A PagerDuty "
            "destination opens an incident when the alert starts firing and resolves it when the firing ends, "
            "cooldown included. Terraform providers older than 1.0.32 get a 400 with code "
            "`terraform_provider_upgrade_required` and nothing is created."
        ),
    )
    @action(detail=True, methods=["POST"], url_path="destinations", required_scopes=["logs:write"])
    def create_destination(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = LogsAlertCreateDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = cast(AlertDestinationData, serializer.validated_data)
        event_kinds = logs_destination_event_kinds(data["type"])

        with transaction.atomic():
            alert = self._get_locked_alert()
            self._require_pipeline_log_access(alert)
            refuse_untrackable_terraform_create(request.headers.get("user-agent") or "")

            def record(
                hog_function_ids: tuple[UUID, ...], *, keeps_legacy_webhook_body: bool = False
            ) -> StoredAlertDestination | None:
                return record_source_destination(
                    team_id=alert.team_id,
                    public_id=alert.id,
                    data=data,
                    event_kinds=row_event_kinds(event_kinds),
                    hog_function_ids=hog_function_ids,
                    hog_function_groups=list_alert_destination_groups(
                        team_id=alert.team_id, alert_id=str(alert.id), allowed_event_ids=LOGS_ALERT_EVENT_IDS
                    ),
                    keeps_legacy_webhook_body=keeps_legacy_webhook_body,
                    # A handback to the logs stack after `alert` was read would leave a row nothing sends.
                    only_while_platform_owned=not hog_function_ids,
                )

            hog_function_ids: tuple[UUID, ...] = ()
            try:
                stored = (
                    record((), keeps_legacy_webhook_body=self._stock_webhook_sends_legacy_body(alert, data))
                    if alert.platform_owned
                    else None
                )
                # Only the platform sends a row, so an alert the logs stack evaluates sends through HogFunctions.
                if stored is None:
                    hog_function_ids = create_alert_destination_hog_functions(
                        build_logs_destination_configs(alert_id=str(alert.id), alert_name=alert.name, data=data),
                        team_id=alert.team_id,
                        created_by_id=cast(User, request.user).id,
                        alert_id=str(alert.id),
                        allowed_event_ids=LOGS_ALERT_EVENT_IDS,
                    )
                    stored = record(hog_function_ids)
            except AlertDestinationValidationError as error:
                raise as_drf_validation_error(error)

        report_user_action(
            request.user,
            "logs alert destination created",
            {"alert_id": str(alert.id), "type": data["type"], "event_kinds": event_kinds},
            request=request,
        )
        response = LogsAlertCreatedDestinationResponseSerializer(
            {"id": stored.id if stored else None, "hog_function_ids": list(hog_function_ids)}
        )
        return Response(response.data, status=201)

    @staticmethod
    def _stock_webhook_sends_legacy_body(alert: LogsAlertConfiguration, data: AlertDestinationData) -> bool:
        """Whether a stock webhook HogFunction on this alert would send the legacy body. It does while a
        customized destination keeps the alert on the HogFunction path, and a row on a team the webhook
        body flags moved off the legacy body would not, so the row keeps it as the conversion does."""
        if data["type"] != DestinationType.WEBHOOK:
            return False
        return (
            choose_delivery_path(
                source=SourceKind.LOGS,
                team_id=alert.team_id,
                alert_id=str(alert.id),
                allowed_event_ids=LOGS_ALERT_EVENT_IDS,
            )
            == DeliveryPath.HOG_FUNCTION
        )

    @extend_schema(
        request=LogsAlertDeleteDestinationSerializer,
        responses={204: None},
        description="Delete a notification destination by deleting its HogFunction group atomically.",
    )
    @action(detail=True, methods=["POST"], url_path="destinations/delete", required_scopes=["logs:write"])
    def delete_destination(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = LogsAlertDeleteDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        hog_function_ids = serializer.validated_data["hog_function_ids"]
        destination_ids = serializer.validated_data["destination_ids"]

        with transaction.atomic():
            alert = self._get_locked_alert()
            self._require_pipeline_log_access(alert)
            groups = list_alert_destination_groups(
                team_id=self.team_id,
                alert_id=str(alert.id),
                allowed_event_ids=LOGS_ALERT_EVENT_IDS,
            )
            largest_server_group = max((len(group.hog_function_ids) for group in groups), default=0)
            if len(hog_function_ids) > max(MAX_DESTINATION_IDS_PER_DELETE_REQUEST, largest_server_group):
                raise ValidationError({"hog_function_ids": "Too many destination IDs."})
            try:
                retired = copied_by_source_rows(
                    team_id=self.team_id, public_id=alert.id, hog_function_ids=hog_function_ids
                ).difference(
                    owned_alert_destination_ids(
                        team_id=self.team_id,
                        alert_id=str(alert.id),
                        allowed_event_ids=LOGS_ALERT_EVENT_IDS,
                        hog_function_ids=hog_function_ids,
                    )
                )
                soft_delete_alert_destinations(
                    team_id=self.team_id,
                    alert_id=str(alert.id),
                    allowed_event_ids=LOGS_ALERT_EVENT_IDS,
                    hog_function_ids=[i for i in hog_function_ids if i not in retired],
                )
                deleted = delete_source_destination_rows(
                    team_id=self.team_id,
                    public_id=alert.id,
                    destination_ids=destination_ids,
                    hog_function_ids=hog_function_ids,
                )
                # A row named by its id takes its HogFunctions with it. One deleted elsewhere is no longer the alert's.
                remaining = owned_alert_destination_ids(
                    team_id=self.team_id,
                    alert_id=str(alert.id),
                    allowed_event_ids=LOGS_ALERT_EVENT_IDS,
                    hog_function_ids=deleted.copied_hog_function_ids.difference(hog_function_ids),
                )
                if remaining:
                    soft_delete_alert_destinations(
                        team_id=self.team_id,
                        alert_id=str(alert.id),
                        allowed_event_ids=LOGS_ALERT_EVENT_IDS,
                        hog_function_ids=sorted(remaining, key=str),
                    )
            except AlertDestinationValidationError as error:
                raise as_drf_validation_error(error)

        report_user_action(
            request.user,
            "logs alert destination deleted",
            {"alert_id": str(alert.id), "count": len(hog_function_ids) + len(remaining)},
            request=request,
        )
        return Response(status=204)

    @extend_schema(
        request=LogsAlertCustomizeDestinationSerializer,
        responses={200: LogsAlertDestinationResponseSerializer},
        description=(
            "Make a destination's message editable. A destination that sends the standard message from the "
            "alerts platform gets HogFunctions with that message, one per event kind, and stops sending from "
            "the platform. A destination that already has HogFunctions keeps them. Returns the HogFunction IDs "
            "to edit."
        ),
    )
    # It writes HogFunctions, which the HogFunction API asks `hog_function:write` for.
    @action(
        detail=True,
        methods=["POST"],
        url_path="destinations/customize",
        required_scopes=["logs:write", "hog_function:write"],
    )
    def customize_destination(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = LogsAlertCustomizeDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            alert = self._get_locked_alert()
            self._require_pipeline_log_access(alert)
            try:
                customized = customize_source_destination(
                    team_id=alert.team_id,
                    alert_id=alert.id,
                    allowed_event_ids=LOGS_ALERT_EVENT_IDS,
                    allowed_destination_types=LOGS_DESTINATION_TYPES,
                    destination_id=serializer.validated_data["destination_id"],
                    hog_function_ids=serializer.validated_data["hog_function_ids"],
                    build_configs=lambda data, event_kinds: build_logs_destination_configs(
                        alert_id=str(alert.id), alert_name=alert.name, data=data, hears=event_kinds
                    ),
                    created_by_id=cast(User, request.user).id,
                )
            except AlertDestinationValidationError as error:
                raise as_drf_validation_error(error)

        report_user_action(
            request.user,
            "logs alert destination customized",
            {"alert_id": str(alert.id), "type": customized.destination_type, "created": customized.created},
            request=request,
        )
        response = LogsAlertDestinationResponseSerializer({"hog_function_ids": list(customized.hog_function_ids)})
        return Response(response.data)

    @extend_schema(
        request=LogsAlertResetDestinationSerializer,
        responses={200: LogsAlertResetDestinationResponseSerializer},
        description=(
            "Send a customized destination's standard message again. Its HogFunctions are deleted, with their "
            "edits, and the alerts platform sends it from then on. Only an alert the alerts platform checks can "
            "be reset."
        ),
    )
    @action(detail=True, methods=["POST"], url_path="destinations/reset", required_scopes=["logs:write"])
    def reset_destination(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = LogsAlertResetDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            alert = self._get_locked_alert()
            self._require_pipeline_log_access(alert)
            try:
                reset = reset_source_destination(
                    team_id=alert.team_id,
                    alert_id=alert.id,
                    allowed_event_ids=LOGS_ALERT_EVENT_IDS,
                    allowed_destination_types=LOGS_DESTINATION_TYPES,
                    hog_function_ids=serializer.validated_data["hog_function_ids"],
                    row_event_kinds=lambda destination_type: row_event_kinds(
                        logs_destination_event_kinds(DestinationType(destination_type))
                    ),
                )
            except AlertDestinationValidationError as error:
                raise as_drf_validation_error(error)

        report_user_action(
            request.user,
            "logs alert destination reset",
            {"alert_id": str(alert.id), "type": reset.destination_type},
            request=request,
        )
        return Response(LogsAlertResetDestinationResponseSerializer({"id": reset.destination_id}).data)

    @extend_schema(
        parameters=[LogsAlertDestinationSendsQuerySerializer],
        responses={200: LogsAlertDestinationSendSerializer(many=True)},
        description=(
            "The last messages sent to one destination of this alert in the past 7 days, newest first, "
            "on both delivery paths, with whether each one succeeded."
        ),
    )
    @action(
        detail=True,
        methods=["GET"],
        url_path="destinations/sends",
        required_scopes=["logs:read"],
        pagination_class=None,
    )
    def destination_sends(self, request: Request, *args: object, **kwargs: object) -> Response:
        alert = self.get_object()
        query = LogsAlertDestinationSendsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        owned = owned_alert_destination_ids(
            team_id=self.team_id,
            alert_id=str(alert.id),
            allowed_event_ids=LOGS_ALERT_EVENT_IDS,
            hog_function_ids=query.validated_data["hog_function_ids"],
        )
        sends = recent_destination_sends(
            team_id=self.team_id, destination_ids=[str(i) for i in owned], limit=MAX_DESTINATION_SENDS
        )
        return Response(LogsAlertDestinationSendSerializer(sends, many=True).data)

    @extend_schema(
        request=None,
        responses={200: LogsAlertEventSerializer(many=True)},
        description=(
            "Paginated event history for this alert, newest first. Returns state transitions, "
            "errored checks, and user-initiated control-plane rows (reset, enable/disable, "
            "snooze/unsnooze, threshold change) — quiet no-op check rows (where state didn't "
            "change and there was no error) are filtered out since only the last 10 are kept "
            "and they carry no forensic value. Optional `?kind=...` narrows to a single kind. "
            "For an alert the alerts platform evaluates, checks since it took the alert over come "
            "from the platform's check history. So do control-plane rows from the oldest one the "
            "platform recorded onward."
        ),
    )
    @action(detail=True, methods=["GET"], url_path="events", required_scopes=["logs:read"])
    def events(self, request: Request, *args: object, **kwargs: object) -> Response:
        alert = self.get_object()
        queryset = (
            LogsAlertEvent.objects.filter(alert_id=alert.id)
            .filter(
                ~Q(kind=LogsAlertEvent.Kind.CHECK) | Q(error_message__isnull=False) | ~Q(state_before=F("state_after"))
            )
            .order_by("-created_at")
        )

        kind = request.query_params.get("kind")
        if kind is not None:
            valid_kinds = LogsAlertEvent.Kind.values
            if kind not in valid_kinds:
                raise ValidationError({"kind": f"Must be one of {sorted(valid_kinds)}."})
            queryset = queryset.filter(kind=kind)

        paginator = cast(LimitOffsetPagination, self.paginator)
        rows_needed = paginator.get_offset(request) + (paginator.get_limit(request) or 0)
        if alert.platform_owned and rows_needed > MAX_MERGED_EVENT_ROWS:
            raise ValidationError({"offset": f"Offset plus limit must be at most {MAX_MERGED_EVENT_ROWS}."})
        history = _with_platform_history(alert, queryset, kind=kind, rows_needed=rows_needed)
        page = self.paginate_queryset(history)
        rows = list(history if page is None else page)
        data = LogsAlertEventSerializer(rows, many=True).data
        # The checks count every log, so a member who cannot see pipeline logs gets the state changes without
        # the counts, unless the check is on record as having read none. A check the logs stack made kept
        # no record of what it read.
        if pipeline_logs_hidden(team_id=alert.team_id, user=request.user, filters={}):
            app_log_checks = history.app_log_checks if isinstance(history, _EventWindow) else frozenset()
            for row, event in zip(rows, data):
                if row.id not in app_log_checks:
                    event["result_count"] = None
                    event["threshold_breached"] = None
        return Response(data) if page is None else self.get_paginated_response(data)

    @extend_schema(
        request=None,
        responses={200: LogsAlertConfigurationSerializer},
        description="Reset a broken alert. Clears the consecutive-failure counter and schedules an immediate recheck.",
    )
    @action(detail=True, methods=["POST"], url_path="reset", required_scopes=["logs:write"])
    def reset(self, request: Request, *args: object, **kwargs: object) -> Response:
        with transaction.atomic():
            # The logs row first, then the platform copy: an edit takes the two locks in that order, and the
            # opposite order deadlocks against it.
            alert = self._get_locked_alert()
            # A reset restarts the checks, like turning the alert on.
            self._require_pipeline_log_access(alert)
            previous_failures = alert.consecutive_failures
            if alert.platform_owned:
                # The platform skips a broken alert, so the reset has to reach its copy. Its state decides,
                # because the logs row of an alert the platform owns does not move.
                platform_failures = reset_broken(team_id=alert.team_id, public_id=alert.id, at=timezone.now())
                if platform_failures is None:
                    raise ValidationError({"state": "Only broken alerts can be reset."})
                previous_failures = platform_failures
            if not alert.has_no_logs_row:
                self._reset_logs_row(alert)
            # The model's auto-signal skips these fields (signal_exclusions silences
            # engine-driven churn) so we log the user-initiated reset explicitly.
            log_activity(
                organization_id=self.team.organization_id,
                team_id=self.team_id,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
                item_id=alert.id,
                scope="LogsAlertConfiguration",
                activity="reset",
                detail=Detail(
                    name=alert.name,
                    changes=[
                        Change(
                            type="LogsAlertConfiguration",
                            action="changed",
                            field="state",
                            before="broken",
                            after="not_firing",
                        ),
                        Change(
                            type="LogsAlertConfiguration",
                            action="changed",
                            field="consecutive_failures",
                            before=previous_failures,
                            after=0,
                        ),
                    ],
                ),
            )
        report_user_action(request.user, "logs alert reset", {"alert_id": str(alert.id)}, request=request)
        return Response(self.get_serializer(alert).data)

    @staticmethod
    def _reset_logs_row(alert: LogsAlertConfiguration) -> None:
        if not alert.platform_owned:
            try:
                outcome = apply_user_reset(alert.to_snapshot())
            except InvalidTransition:
                raise ValidationError({"state": "Only broken alerts can be reset."})
            update_fields = apply_outcome(alert, outcome, kind=LogsAlertEvent.Kind.RESET)
            update_fields.extend(alert.clear_next_check())
            alert.save(update_fields=update_fields)
        else:
            # The platform's copy is the alert, so its logs row keeps its state. Nothing else records the
            # reset that the alert's timeline needs, because the platform's history writes no row for it.
            LogsAlertEvent.objects.create(
                alert=alert,
                kind=LogsAlertEvent.Kind.RESET,
                threshold_breached=False,
                state_before=LogsAlertConfiguration.State.BROKEN,
                state_after=LogsAlertConfiguration.State.NOT_FIRING,
            )

    @extend_schema(
        request=LogsAlertSimulateRequestSerializer,
        responses={200: LogsAlertSimulateResponseSerializer},
        description="Simulate a logs alert on historical data using the full state machine. "
        "Read-only — no alert check records are created.",
    )
    @action(detail=False, methods=["POST"], url_path="simulate", required_scopes=["logs:read"])
    def simulate(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = LogsAlertSimulateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        date_from_dt = relative_date_parse(data["date_from"], ZoneInfo("UTC"))
        date_to_dt = datetime.now(UTC)
        window_minutes = data["window_minutes"]

        fake_alert = LogsAlertConfiguration(
            team=self.team,
            filters=data["filters"],
            threshold_count=data["threshold_count"],
            threshold_operator=data["threshold_operator"],
            window_minutes=window_minutes,
            check_interval_minutes=data["check_interval_minutes"],
        )
        cadence_minutes = fake_alert.check_interval_minutes

        sparse_buckets: list[BucketedCount] = AlertCheckQuery(
            team=self.team,
            alert=fake_alert,
            date_from=date_from_dt,
            date_to=date_to_dt,
            user=request.user if isinstance(request.user, User) else None,
        ).execute_bucketed(interval_minutes=cadence_minutes, limit=MAX_SIMULATE_BUCKETS)

        cadence_buckets = _fill_empty_buckets(sparse_buckets, date_from_dt, date_to_dt, cadence_minutes)

        # ALLOWED_WINDOW_MINUTES is bounded below by the configured cadence,
        # so integer division here is always >= 1.
        buckets_per_window = window_minutes // cadence_minutes
        counts = [b.count for b in cadence_buckets]
        rolling_counts: list[int] = []
        # Bucket i represents `[T_i, T_i + check_interval)`. The actual evaluator
        # at moment T queries `[T - window, T)` — purely past — so the simulator's
        # rolling sum at bucket time T_i must exclude bucket i (which holds future
        # data) and sum the previous `buckets_per_window` buckets ending just
        # before T_i. Without this, the simulator looks `check_interval` minutes
        # into the future and produces fire/resolve transitions that don't match
        # production.
        for i in range(len(counts)):
            window_start = max(0, i - buckets_per_window)
            rolling_counts.append(sum(counts[window_start:i]))

        threshold = data["threshold_count"]
        is_above = data["threshold_operator"] == LogsAlertConfiguration.ThresholdOperator.ABOVE
        evaluation_periods = data.get("evaluation_periods", 1)
        datapoints_to_alarm = data.get("datapoints_to_alarm", 1)
        cooldown_minutes = data.get("cooldown_minutes", 0)

        # Run the full state machine over the bucketed results
        snapshot = AlertSnapshot(
            state=AlertState.NOT_FIRING,
            evaluation_periods=evaluation_periods,
            datapoints_to_alarm=datapoints_to_alarm,
            cooldown_minutes=cooldown_minutes,
            last_notified_at=None,
            snooze_until=None,
            consecutive_failures=0,
            recent_events_breached=(),
        )

        result_buckets = []
        fire_count = 0
        resolve_count = 0

        for i, bucket in enumerate(cadence_buckets):
            window_count = rolling_counts[i]
            breached = window_count > threshold if is_above else window_count < threshold
            check = CheckResult(result_count=window_count, threshold_breached=breached)
            prev_state = snapshot.state
            outcome: AlertCheckOutcome = evaluate_alert_check(snapshot, check, bucket.timestamp)

            if outcome.notification == NotificationAction.FIRE:
                fire_count += 1
            elif outcome.notification == NotificationAction.RESOLVE:
                resolve_count += 1

            # Build the recent window including this check (same as what the state machine saw)
            recent = (breached, *snapshot.recent_events_breached)[:evaluation_periods]

            # Detect cooldown suppression: state changed but notification was suppressed
            cooldown_suppressed = (
                outcome.notification == NotificationAction.NONE
                and outcome.new_state != prev_state
                and outcome.new_state in (AlertState.FIRING, AlertState.NOT_FIRING)
                and prev_state in (AlertState.FIRING, AlertState.NOT_FIRING, AlertState.PENDING_RESOLVE)
                and breached != (prev_state == AlertState.NOT_FIRING)
            )

            reason = _build_reason(
                prev_state=prev_state,
                outcome=outcome,
                window_count=window_count,
                threshold=threshold,
                is_above=is_above,
                breached=breached,
                recent_window=recent,
                n=datapoints_to_alarm,
                m=evaluation_periods,
                cooldown_suppressed=cooldown_suppressed,
            )

            result_buckets.append(
                {
                    "timestamp": bucket.timestamp.isoformat(),
                    "count": window_count,
                    "threshold_breached": breached,
                    "state": outcome.new_state.value,
                    "notification": outcome.notification.value,
                    "reason": reason,
                }
            )

            # Advance the snapshot for the next iteration
            snapshot = AlertSnapshot(
                state=outcome.new_state,
                evaluation_periods=evaluation_periods,
                datapoints_to_alarm=datapoints_to_alarm,
                cooldown_minutes=cooldown_minutes,
                last_notified_at=bucket.timestamp if outcome.update_last_notified_at else snapshot.last_notified_at,
                snooze_until=None,
                consecutive_failures=outcome.consecutive_failures,
                recent_events_breached=recent,
            )

        response_data = {
            "buckets": result_buckets,
            "fire_count": fire_count,
            "resolve_count": resolve_count,
            "total_buckets": len(result_buckets),
            "threshold_count": threshold,
            "threshold_operator": data["threshold_operator"],
        }

        response_serializer = LogsAlertSimulateResponseSerializer(response_data)
        return Response(response_serializer.data)

    def _track(self, action: Literal["created", "updated", "deleted"], instance: LogsAlertConfiguration) -> None:
        report_user_action(
            self.request.user,
            f"alert {action}",
            {
                "alert_id": str(instance.id),
                "alert_name": instance.name,
                "config_type": "LogsAlertConfig",
                "check_interval_minutes": instance.check_interval_minutes,
                "enabled": instance.enabled,
                "threshold_count": instance.threshold_count,
                "threshold_operator": instance.threshold_operator,
                "window_minutes": instance.window_minutes,
            },
            team=self.team,
            request=self.request,
        )

    def perform_create(self, serializer) -> None:
        self._track("created", serializer.save())

    def perform_update(self, serializer) -> None:
        self._track("updated", serializer.save())

    def perform_destroy(self, instance: LogsAlertConfiguration) -> None:
        # Checked before the delete, which for an alert with no logs row must run outside a transaction.
        with transaction.atomic():
            self._require_pipeline_log_access(instance)
        deleted = (
            delete_native(team_id=instance.team_id, alert_id=instance.id)
            if instance.has_no_logs_row
            else delete_alert(team_id=instance.team_id, alert_id=instance.id)
        )
        if deleted:
            # Robust, so an analytics failure, such as a malformed Referer, cannot fail a committed delete.
            transaction.on_commit(lambda: self._track("deleted", instance), robust=True)
