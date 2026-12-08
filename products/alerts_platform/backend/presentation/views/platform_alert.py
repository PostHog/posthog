import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from functools import cache, cached_property
from typing import Any, Final, Literal, cast
from uuid import UUID

from django.db import models, transaction
from django.utils import timezone

from drf_spectacular.utils import OpenApiResponse, PolymorphicProxySerializer, extend_schema, extend_schema_field
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.hogql.database.schema.logs import PIPELINE_LOG_SERVICE_NAMES

from posthog import permissions
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import PrecountedLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.event_usage import report_user_action
from posthog.exceptions import Conflict, as_drf_validation_error
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.permissions import (
    FEATURE_FLAG_REQUIRED_ERROR_CODE,
    get_authenticator_client,
    get_authenticator_scoped_team_ids,
    get_authenticator_scopes,
)
from posthog.scopes.catalog import APIScopeObject
from posthog.scopes.checks import scopes_not_covered

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.alerts_platform.backend.facade import api as platform_api
from products.alerts_platform.backend.facade.contracts import (
    DEFAULT_MAX_INSTANCES,
    MANAGED_VIA_HELP,
    MAX_INSTANCES_CEILING,
    MAX_SOURCE_EVALUATION_PERIODS,
    MAX_STORED_INTEGER,
    AlertDestinationData,
    AlertDestinationValidationError,
    AlertEventKind,
    DestinationType,
    Grouping,
    GroupingMode,
    InvalidPlatformAlertEdit,
    NewAlertDestination,
    OnOverflow,
    PlatformAlertConfigurationEdit,
    PlatformAlertConfigurationView,
    PlatformAlertCreateRefused,
    PlatformAlertNotEditable,
    PlatformAlertReader,
    SourceConfigSpec,
    SourceKind,
    UnknownPlatformAlertGroup,
)
from products.alerts_platform.backend.facade.enums import (
    PlatformAlertCheckStatus,
    PlatformAlertConfigurationRecurrenceUnit,
    PlatformAlertConfigurationSourceKind,
    PlatformAlertKind,
    PlatformAlertOwner,
    PlatformAlertState,
)
from products.alerts_platform.backend.facade.source_configs import editable_source_configs
from products.alerts_platform.backend.presentation.views.platform_alert_destinations import (
    MAX_DESTINATIONS_PER_ALERT,
    PlatformAlertCreateDestinationSerializer,
    PlatformAlertDeleteDestinationSerializer,
    PlatformAlertDestinationSerializer,
    check_slack_workspace,
    serialized_destination,
)
from products.alerts_platform.backend.presentation.views.platform_alert_list_extras import (
    ConfigurationExtras,
    list_extras,
)
from products.alerts_platform.backend.presentation.views.schedule_restriction import ScheduleRestrictionField

PLATFORM_ALERTS_FLAG: Final = "platform-alerts"

RULE_LABELS_HELP = (
    'Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. '
    "Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. "
    "Values cannot use templates."
)
RULE_ANNOTATIONS_HELP = (
    'Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use '
    "{{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation "
    "whose name ends in _url must start with https://."
)


class PlatformAlertSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique identifier of this alert instance.")
    grouping_key = serializers.CharField(
        read_only=True,
        help_text="Key of the result group this instance tracks. Empty when the source does not group results.",
    )
    state = serializers.ChoiceField(
        choices=PlatformAlertState.choices,
        read_only=True,
        help_text="Current state of this alert instance.",
    )
    firing_started_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When the current firing started. Null when the instance is not firing.",
    )
    last_notified_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When a notification was last sent for this instance."
    )
    snooze_until = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="Time until which notifications are snoozed. Null when not snoozed.",
    )
    labels = serializers.DictField(
        child=serializers.CharField(),
        read_only=True,
        help_text="Result labels and their values for the group this instance tracks, such as "
        '{"service_name": "checkout"}. Empty when the source does not group results.',
    )


class GroupingSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(
        choices=GroupingMode.choices,
        help_text="single keeps one instance for the whole alert. by_result_labels keeps one instance per "
        "distinct value of the labels in keys, so each group fires and resolves on its own.",
    )
    keys = serializers.ListField(
        child=serializers.CharField(),
        default=list,
        help_text="Result labels whose values make a group, such as service_name. Empty for mode single, "
        "required for by_result_labels. Changing them deletes the existing instances and closes their "
        "notification threads without a message.",
    )
    max_instances = serializers.IntegerField(
        min_value=1,
        max_value=MAX_INSTANCES_CEILING,
        default=DEFAULT_MAX_INSTANCES,
        help_text="Most instances the alert keeps at once. Groups past it are not tracked, and the last "
        "message says how many were left out.",
    )
    on_overflow = serializers.ChoiceField(
        choices=OnOverflow.choices,
        default=OnOverflow.DEGRADE_VISIBLE.value,
        help_text="What happens to groups past max_instances. degrade_visible names how many were left out.",
    )

    def validate(self, attrs: dict[str, Any]) -> Grouping:
        # A partial update makes every nested field optional, but a grouping is replaced whole.
        if "mode" not in attrs:
            raise ValidationError({"mode": "This field is required."})
        try:
            return Grouping.from_stored(attrs)
        except ValueError as error:
            raise ValidationError(str(error)) from error


class PlatformAlertStateIntervalSerializer(serializers.Serializer):
    start = serializers.DateTimeField(help_text="Interval start, inclusive.")
    end = serializers.DateTimeField(help_text="Interval end, exclusive.")
    state = serializers.ChoiceField(
        choices=PlatformAlertState.choices, help_text="The whole alert's state during the interval."
    )
    enabled = serializers.BooleanField(help_text="Whether the alert was enabled during the interval.")


class PlatformAlertConfigurationSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique identifier of the alert configuration.")
    name = serializers.CharField(read_only=True, help_text="Human-readable name of the alert.")
    enabled = serializers.BooleanField(read_only=True, help_text="Whether the alert is evaluated on schedule.")
    source_kind = serializers.ChoiceField(
        choices=PlatformAlertConfigurationSourceKind.choices,
        read_only=True,
        help_text="Product whose data the alert evaluates.",
    )
    alert_kind = serializers.ChoiceField(
        choices=PlatformAlertKind.choices,
        read_only=True,
        help_text="How the alert's checks decide. threshold compares a value with a bound. appearance announces "
        "each new, or returning, identity once, such as a new log pattern.",
    )
    source_config = serializers.DictField(
        child=serializers.JSONField(),
        read_only=True,
        help_text=(
            "Source-specific settings. The shape depends on source_kind. The bound the alert is evaluated "
            "against is under the condition key."
        ),
    )
    check_interval_minutes = serializers.IntegerField(
        read_only=True,
        help_text="Minutes between scheduled checks. Applies when recurrence_unit is null.",
    )
    recurrence_unit = serializers.ChoiceField(
        choices=PlatformAlertConfigurationRecurrenceUnit.choices,
        read_only=True,
        allow_null=True,
        help_text="Calendar unit the alert recurs on. Null means it recurs on check_interval_minutes.",
    )
    anchor_time = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Local time (HH:MM in the project timezone) a calendar recurrence lands on. "
        "Null means the default anchor for the unit.",
    )
    evaluation_periods = serializers.IntegerField(
        read_only=True, help_text="Number of recent checks considered when deciding to fire."
    )
    datapoints_to_alarm = serializers.IntegerField(
        read_only=True, help_text="Number of breaching checks within evaluation_periods required to fire."
    )
    cooldown_minutes = serializers.IntegerField(
        read_only=True, help_text="Minimum minutes between notifications for the same alert."
    )
    send_resolved = serializers.BooleanField(
        read_only=True,
        help_text="False stops the message destinations get when a firing ends. True sends the resolve messages "
        "the source sends, and insight alerts send none. Incident destinations always get the resolve, so their "
        "incidents close.",
    )
    schedule_restriction = ScheduleRestrictionField(
        read_only=True,
        allow_null=True,
        help_text="Blocked local time windows (HH:MM in the project timezone) when the alert does not run. "
        "Null means no quiet hours.",
    )
    next_check_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the next check is due. Null when no check is scheduled."
    )
    consecutive_failures = serializers.IntegerField(
        read_only=True, help_text="Number of checks in a row that failed to evaluate."
    )
    legacy_configuration_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text="ID of the legacy source configuration this row was backfilled from. "
        "Null for alerts created on the platform.",
    )
    grouping = GroupingSerializer(read_only=True, help_text="How the alert splits its results into instances.")
    snooze_until = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="Time until which every instance's notifications are muted. Null when not muted. "
        "An instance's own snooze_until mutes one group, and the later of the two holds.",
    )
    check_status = serializers.ChoiceField(
        choices=PlatformAlertCheckStatus.choices,
        read_only=True,
        help_text="Whether the alert's checks succeed. Holds for every instance, because a failed check "
        "names no group.",
    )
    overflowed_groups = serializers.IntegerField(
        read_only=True,
        help_text="New groups the last successful check could not track because the alert already held "
        "grouping.max_instances instances. 0 when every group fit.",
    )
    overflow_is_lower_bound = serializers.BooleanField(
        read_only=True,
        help_text="Whether the last successful check cut its results before counting overflowed_groups. "
        "When true, more groups than overflowed_groups may be untracked.",
    )
    owner = serializers.ChoiceField(
        choices=PlatformAlertOwner.choices,
        read_only=True,
        help_text="Which stack evaluates and delivers the alert. Only an alert the platform owns can be "
        "edited here. The source product's own API edits the rest.",
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When the configuration was created.")
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the configuration was last changed.")
    alerts = PlatformAlertSerializer(
        many=True,
        read_only=True,
        help_text="Runtime state for each result group of this configuration.",
    )
    labels = serializers.DictField(
        child=serializers.CharField(),
        read_only=True,
        help_text=RULE_LABELS_HELP,
    )
    annotations = serializers.DictField(
        child=serializers.CharField(),
        read_only=True,
        help_text=RULE_ANNOTATIONS_HELP,
    )
    managed_via = serializers.DictField(
        child=serializers.DateTimeField(),
        read_only=True,
        help_text=MANAGED_VIA_HELP,
    )
    created_by = serializers.SerializerMethodField(
        help_text="Who created the alert. Null when it was created by a system or the user is gone. Set on reads "
        "of the list and of one alert."
    )
    last_checked_at = serializers.SerializerMethodField(
        help_text="When the alert was last checked. Null when it has not been checked, or when its check history "
        "could not be read."
    )
    last_error_message = serializers.SerializerMethodField(
        help_text="Error from the alert's last check in the past day, or null when that check succeeded."
    )
    state_timeline = serializers.SerializerMethodField(
        help_text="The whole alert's state over the past 24 hours, oldest first. Each interval holds one state and "
        "one enabled setting. Empty on a create or an edit."
    )
    destination_types = serializers.SerializerMethodField(
        help_text="Types of the alert's enabled notification destinations, such as slack. Empty when it has none."
    )

    def _extras(self, obj: PlatformAlertConfigurationView) -> ConfigurationExtras | None:
        return self.context.get("extras", {}).get(obj.id)

    @extend_schema_field(UserBasicSerializer(allow_null=True))
    def get_created_by(self, obj: PlatformAlertConfigurationView) -> dict[str, Any] | None:
        extras = self._extras(obj)
        return UserBasicSerializer(extras.created_by).data if extras and extras.created_by else None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_checked_at(self, obj: PlatformAlertConfigurationView) -> datetime | None:
        extras = self._extras(obj)
        return extras.last_checked_at if extras else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_last_error_message(self, obj: PlatformAlertConfigurationView) -> str | None:
        extras = self._extras(obj)
        return extras.last_error_message if extras else None

    @extend_schema_field(PlatformAlertStateIntervalSerializer(many=True))
    def get_state_timeline(self, obj: PlatformAlertConfigurationView) -> list[dict[str, Any]]:
        extras = self._extras(obj)
        if extras is None:
            return []
        return list(
            PlatformAlertStateIntervalSerializer(
                [asdict(interval) for interval in extras.state_timeline], many=True
            ).data
        )

    @extend_schema_field(serializers.ListField(child=serializers.ChoiceField(choices=DestinationType.choices)))
    def get_destination_types(self, obj: PlatformAlertConfigurationView) -> list[str]:
        extras = self._extras(obj)
        return list(extras.destination_types) if extras else []


class PlatformAlertConfigurationListQuerySerializer(serializers.Serializer):
    legacy_configuration_id = serializers.UUIDField(
        required=False,
        help_text="Only the alert copied from, or created with, this source configuration, such as a logs alert's id.",
    )
    source_kind = serializers.ChoiceField(
        required=False,
        choices=PlatformAlertConfigurationSourceKind.choices,
        help_text="Only alerts of this source kind, such as metrics. A kind the caller cannot read returns no alerts.",
    )
    created_by = serializers.UUIDField(
        required=False,
        help_text="Only alerts created by the user with this UUID.",
    )


class PlatformAlertSourceKindFacetValueSerializer(serializers.Serializer):
    value = serializers.ChoiceField(
        choices=PlatformAlertConfigurationSourceKind.choices, help_text="The source kind, as `source_kind` takes it."
    )
    count = serializers.IntegerField(help_text="How many alerts are of this source kind.")


class PlatformAlertFacetsSerializer(serializers.Serializer):
    source_kinds = PlatformAlertSourceKindFacetValueSerializer(
        many=True, help_text="Each source kind with at least one alert."
    )


# A configuration shows the source product's data (its filters and firing state), so a reader
# also needs read access to that product. `alert:read` alone must not reveal it.
SOURCE_KIND_RESOURCE: dict[str, APIScopeObject] = {
    PlatformAlertConfigurationSourceKind.LOGS.value: "logs",
    PlatformAlertConfigurationSourceKind.WAREHOUSE_SOURCE.value: "external_data_source",
    PlatformAlertConfigurationSourceKind.WAREHOUSE_DESTINATION.value: "external_data_source",
    PlatformAlertConfigurationSourceKind.METRICS.value: "metrics",
    PlatformAlertConfigurationSourceKind.TRACES.value: "tracing",
    PlatformAlertConfigurationSourceKind.ERROR_TRACKING.value: "error_tracking",
    PlatformAlertConfigurationSourceKind.INSIGHT.value: "insight",
}


class PlatformAlertConfigurationEditSerializer(serializers.Serializer):
    """The settings an edit can change. Each source kind subclasses it with a typed `source_config`."""

    # A plain string: each subclass serves one kind, and the request schema's discriminator lists them.
    source_kind = serializers.CharField(
        help_text="Product whose data the alert evaluates. It cannot change, so it must match the stored value.",
    )
    name = serializers.CharField(max_length=255, help_text="Human-readable name of the alert.")
    enabled = serializers.BooleanField(help_text="Whether the alert is evaluated on schedule.")
    source_config = serializers.JSONField(help_text="Source-specific settings. The shape depends on source_kind.")
    grouping = GroupingSerializer(help_text="How the alert splits its results into instances.")
    schedule_restriction = ScheduleRestrictionField(
        allow_null=True,
        help_text="Blocked local time windows (HH:MM in the project timezone) when the alert does not notify. "
        "Null means no quiet hours.",
    )
    evaluation_periods = serializers.IntegerField(
        min_value=1,
        max_value=MAX_SOURCE_EVALUATION_PERIODS,
        help_text="Number of recent checks considered when deciding to fire. Most source kinds allow up to 10; "
        "metrics alerts allow up to 1441.",
    )
    datapoints_to_alarm = serializers.IntegerField(
        min_value=1,
        max_value=MAX_SOURCE_EVALUATION_PERIODS,
        help_text="Number of breaching checks within evaluation_periods required to fire. "
        "Cannot exceed evaluation_periods.",
    )
    cooldown_minutes = serializers.IntegerField(
        min_value=0,
        max_value=MAX_STORED_INTEGER,
        help_text="Minimum minutes between notifications for the same alert.",
    )
    # Optional, so a full update that leaves them out keeps what is stored.
    send_resolved = serializers.BooleanField(
        required=False,
        help_text="False stops the message destinations get when a firing ends. True sends the resolve messages "
        "the source sends, and insight alerts send none. Incident destinations always get the resolve, so their "
        "incidents close.",
    )
    labels = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text=RULE_LABELS_HELP,
    )
    annotations = serializers.DictField(
        child=serializers.CharField(trim_whitespace=False),
        required=False,
        help_text=RULE_ANNOTATIONS_HELP,
    )


def _typed_edit_serializer(
    source: SourceKind, spec: SourceConfigSpec
) -> type[PlatformAlertConfigurationEditSerializer]:
    """The edit serializer for one source kind, whose `source_config` is described by the source's model."""
    # Pascal case, so a kind like `warehouse_source` names its schema component `WarehouseSource...`.
    prefix = "".join(part.capitalize() for part in source.value.split("_"))
    source_config_field = extend_schema_field(spec.model)(  # type: ignore[arg-type]
        type(f"{prefix}PlatformAlertSourceConfigField", (serializers.JSONField,), {})
    )
    fields: dict[str, serializers.Field] = {
        "source_config": source_config_field(
            help_text=f"Settings for a {source.value} alert. The bound the alert is evaluated against "
            "is under condition."
        )
    }
    native = spec.native
    if native is not None and native.check_intervals and not spec.read_only:
        allowed = ", ".join(str(minutes) for minutes in sorted(native.check_intervals))
        fields["check_interval_minutes"] = serializers.IntegerField(
            min_value=1,
            required=False,
            help_text=f"Minutes between scheduled checks. One of: {allowed}. "
            f"Defaults to {native.check_interval_minutes} on a create. An edit that leaves it out keeps "
            "the stored value.",
        )
    return type(
        f"{prefix}PlatformAlertConfigurationEditSerializer",
        (PlatformAlertConfigurationEditSerializer,),
        fields,
    )


@cache
def edit_serializers() -> dict[str, type[PlatformAlertConfigurationEditSerializer]]:
    """One edit serializer per kind a source registered. Built on first use, because each source's
    schema loads only then."""
    return {source.value: _typed_edit_serializer(source, spec) for source, spec in editable_source_configs().items()}


DEFAULT_ALERT_NAME = "Untitled alert"


# The default of each setting a create may leave out, with the help text that names it.
CREATE_DEFAULTS: dict[str, tuple[Any, str]] = {
    "name": (DEFAULT_ALERT_NAME, f"Defaults to '{DEFAULT_ALERT_NAME}'."),
    "enabled": (True, "Defaults to true."),
    "grouping": (Grouping, "Defaults to mode single."),
    "schedule_restriction": (None, "Defaults to null."),
    "evaluation_periods": (1, "Defaults to 1."),
    "datapoints_to_alarm": (1, "Defaults to 1."),
    "cooldown_minutes": (0, "Defaults to 0."),
    "send_resolved": (True, "Defaults to true."),
}


def _with_default(field: serializers.Field, default: Any, note: str) -> serializers.Field:
    # Built again from the edit field's own arguments, so a create validates every setting as an edit does.
    # DRF records every field's constructor arguments on `_args` and `_kwargs`, which its stubs leave out.
    original: dict[str, Any] = field._kwargs  # type: ignore[attr-defined]
    args: tuple[Any, ...] = field._args  # type: ignore[attr-defined]
    return type(field)(*args, **{**original, "default": default, "help_text": f"{original['help_text']} {note}"})


def _typed_create_serializer(
    edit_serializer: type[PlatformAlertConfigurationEditSerializer],
) -> type[PlatformAlertConfigurationEditSerializer]:
    """The create serializer for one source kind: its edit serializer, with a default for every
    setting but `source_config`, so a create stores each default and a read returns it."""
    declared = edit_serializer._declared_fields
    return type(
        edit_serializer.__name__.replace("Edit", "Create"),
        (edit_serializer,),
        {
            "__doc__": "The settings of a new alert. Every one but source_config has a default, which is stored.",
            "source_kind": serializers.CharField(
                help_text="Product whose data the alert evaluates. It cannot change after the create.",
            ),
            **{name: _with_default(declared[name], default, note) for name, (default, note) in CREATE_DEFAULTS.items()},
        },
    )


@cache
def create_serializers() -> dict[str, type[PlatformAlertConfigurationEditSerializer]]:
    """One create serializer per kind the API can create."""
    creatable = {
        source.value for source, spec in editable_source_configs().items() if spec.creatable and not spec.read_only
    }
    return {
        source_kind: _typed_create_serializer(serializer)
        for source_kind, serializer in edit_serializers().items()
        if source_kind in creatable
    }


PLATFORM_ALERT_CONFIGURATION_CREATE = PolymorphicProxySerializer(
    component_name="PlatformAlertConfigurationCreate",
    serializers=lambda: dict[str, serializers.Serializer | type[serializers.Serializer]](create_serializers()),
    resource_type_field_name="source_kind",
)

CREATE_RESPONSES = {
    201: PlatformAlertConfigurationSerializer,
    400: OpenApiResponse(description="The settings are invalid, or the source refused the create."),
    403: OpenApiResponse(description="The caller cannot write alerts of this source kind."),
    409: OpenApiResponse(description="The URL names an environment, whose alerts are created on its own page."),
}

PLATFORM_ALERT_CONFIGURATION_EDIT = PolymorphicProxySerializer(
    component_name="PlatformAlertConfigurationEdit",
    serializers=lambda: dict[str, serializers.Serializer | type[serializers.Serializer]](edit_serializers()),
    resource_type_field_name="source_kind",
)


class PlatformAlertGroupSnoozeSerializer(serializers.Serializer):
    grouping_key = serializers.CharField(
        max_length=255,
        help_text="Key of the group to snooze, as the grouping_key of one of the alert's instances.",
    )
    snooze_until = serializers.DateTimeField(
        allow_null=True,
        help_text="Time until which this group's notifications are muted. Must be in the future and at most "
        "30 days away. Null clears the group's snooze. The group keeps being checked, and its firing stays open.",
    )


# The same bound a group's snooze has, so the whole alert and one group mute for as long as each other.
MAX_ALERT_SNOOZE: Final = timedelta(days=30)
EVENTS_LOOKBACK: Final = timedelta(days=30)
MAX_EVENTS: Final = 100


class PlatformAlertSnoozeSerializer(serializers.Serializer):
    snooze_until = serializers.DateTimeField(
        allow_null=True,
        help_text="Time until which every group's notifications are muted. Must be in the future and at most "
        "30 days away. Null clears the snooze. The alert keeps being checked.",
    )


class PlatformAlertEventKind(models.TextChoices):
    CHECK = "check", "Check"
    ENABLE = "enable", "Enable"
    DISABLE = "disable", "Disable"
    SNOOZE = "snooze", "Snooze"
    UNSNOOZE = "unsnooze", "Unsnooze"
    RESET = "reset", "Reset"
    CONFIG_CHANGE = "config_change", "Config change"
    HANDBACK = "handback", "Handback"


class PlatformAlertEventSerializer(serializers.Serializer):
    occurred_at = serializers.DateTimeField(help_text="When it happened.")
    kind = serializers.ChoiceField(
        choices=PlatformAlertEventKind.choices,
        help_text="check for a check that moved the alert's state or failed, handback for a logs alert an operator "
        "handed back to the logs stack, else the change a person made.",
    )
    previous_state = serializers.ChoiceField(
        choices=PlatformAlertState.choices, help_text="The alert's state before it."
    )
    state = serializers.ChoiceField(choices=PlatformAlertState.choices, help_text="The alert's state after it.")
    value = serializers.FloatField(
        allow_null=True, help_text="What a check measured. Null for a change, or a check that measured nothing."
    )
    error_message = serializers.CharField(allow_null=True, help_text="Why a check failed. Null otherwise.")
    grouping_key = serializers.CharField(
        allow_blank=True,
        help_text="Key of the group a check moved, as the grouping_key of the alert's instances. Empty for a "
        "change, or for an alert that does not group.",
    )
    condition = serializers.DictField(
        child=serializers.JSONField(),
        help_text="The condition the check was evaluated against, as it was then, so its value reads in that "
        "condition's unit. Empty for a change.",
    )


class PlatformAlertEventsQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False,
        default=50,
        min_value=1,
        max_value=MAX_EVENTS,
        help_text=f"Most events to return, newest first. Up to {MAX_EVENTS}.",
    )


EDIT_RESPONSES = {
    200: PlatformAlertConfigurationSerializer,
    403: OpenApiResponse(description="The caller cannot write alerts of this source kind."),
    404: OpenApiResponse(description="No alert with this id that the caller can read."),
    409: OpenApiResponse(description="The source product owns this alert, so only its own API edits it."),
}


def resource_permitted(
    request: Request,
    user_access_control: UserAccessControl,
    resource: APIScopeObject,
    access_level: Literal["viewer", "editor"],
    scope_action: Literal["read", "write"],
) -> bool:
    if not user_access_control.check_access_level_for_resource(resource, access_level):
        return False
    # Session auth carries no scopes, so only the access-control check applies to it.
    token_scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
    return (
        token_scopes is None
        or "*" in token_scopes
        or not scopes_not_covered(token_scopes, [f"{resource}:{scope_action}"])
    )


def platform_flag_enabled(request: Request, team: Team, flag: str) -> bool:
    return permissions.posthog_feature_flag_enabled(
        flag,
        str(cast(User, request.user).distinct_id),
        organization_id=team.organization_id,
        team_id=team.id,
        caller_properties=get_authenticator_client(getattr(request, "successful_authenticator", None)),
    )


class PlatformAlertsFlagPermission(BasePermission):
    """Lets a caller in when the flag of at least one source kind is on. Each action then serves only
    the kinds whose flag is on."""

    # Each source kind has its own flag, so the message names none of them.
    message = "Alerts are not available for this project yet."
    code = FEATURE_FLAG_REQUIRED_ERROR_CODE

    def has_permission(self, request: Request, view: APIView) -> bool:
        assert isinstance(view, PlatformAlertConfigurationViewSet)
        return bool(view.open_source_kinds)


# What a member who cannot see pipeline logs may still change on an alert that reads them. Anything that
# moves when or how a check decides would show the hidden counts through the alert's state.
_NAME_AND_PAUSE_FIELDS = frozenset({"name", "enabled"})


def _same_value(a: object, b: object) -> bool:
    # Python counts 1, 1.0 and True as equal, but a filter matches each as different text.
    if isinstance(a, dict | list) or isinstance(b, dict | list):
        return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)
    return a == b


class PlatformAlertConfigurationViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    scope_object = "alert"
    scope_object_read_actions = ["list", "retrieve", "destinations", "events", "facets"]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "patch",
        "destroy",
        "create_destination",
        "delete_destination",
    ]
    permission_classes = [PlatformAlertsFlagPermission]
    serializer_class = PlatformAlertConfigurationSerializer
    pagination_class = PrecountedLimitOffsetPagination

    @cached_property
    def open_source_kinds(self) -> frozenset[str]:
        """The kinds whose flag is on for the caller: a kind's `access_flag` when it has one, and
        `platform-alerts` otherwise."""
        specs = editable_source_configs()
        flag_of_kind: dict[str, str] = {}
        for source_kind in SOURCE_KIND_RESOURCE:
            spec = specs.get(SourceKind(source_kind))
            flag_of_kind[source_kind] = (
                spec.access_flag if spec is not None and spec.access_flag else PLATFORM_ALERTS_FLAG
            )
        enabled = {flag: self._flag_enabled(flag) for flag in set(flag_of_kind.values())}
        return frozenset(kind for kind, flag in flag_of_kind.items() if enabled[flag])

    def _flag_required(self, source_kind: str) -> PermissionDenied:
        label = PlatformAlertConfigurationSourceKind(source_kind).label
        return PermissionDenied(
            f"{label} alerts are not available for this project yet.", code=FEATURE_FLAG_REQUIRED_ERROR_CODE
        )

    def _flag_enabled(self, flag: str) -> bool:
        return platform_flag_enabled(self.request, self.team, flag)

    @cached_property
    def canonical_team(self) -> Team:
        # The rows live on the parent team, so a child environment reads its parent's.
        if self.team.parent_team_id is None:
            return self.team
        parent_team = self.team.parent_team
        assert parent_team is not None
        # The scope check before the view ran saw only the URL's team, so a key confined to some
        # projects must reach the parent as well.
        scoped_teams = get_authenticator_scoped_team_ids(getattr(self.request, "successful_authenticator", None))
        if scoped_teams is not None and parent_team.id not in scoped_teams:
            raise PermissionDenied(f"API key does not have access to the requested project: ID {parent_team.id}.")
        return parent_team

    @cached_property
    def user_access_control(self) -> UserAccessControl:
        # Anchored on the team the rows come from, not on the one the URL named. The mixin builds
        # this from `self.team`, which filters access control rows by that team's id, so a deny
        # written on the project would not be seen by a request naming one of its environments
        # while the read still returned the project's rows.
        return UserAccessControl(
            user=cast(User, self.request.user),
            team=self.canonical_team,
            organization_id=self.organization_id,
        )

    def _serialized(self, configuration: PlatformAlertConfigurationView) -> dict[str, Any]:
        """One alert as every response returns it, with what the list shows beside it."""
        extras = list_extras(team_id=self._canonical_team_id(), configurations=[configuration])
        return PlatformAlertConfigurationSerializer(configuration, context={"extras": extras}).data

    def _canonical_team_id(self) -> int:
        return self.canonical_team.id

    def _source_kinds_with(
        self, access_level: Literal["viewer", "editor"], scope_action: Literal["read", "write"]
    ) -> list[str]:
        # The `object_access` hook of a kind gates each read of its alerts. The source's own alert API needs no
        # access to the whole resource and no scope beyond `alert:read`, which this viewset already requires.
        gated_per_object = {kind.value for kind, spec in editable_source_configs().items() if spec.object_access}
        return [
            source_kind
            for source_kind, resource in SOURCE_KIND_RESOURCE.items()
            if source_kind in self.open_source_kinds
            and (
                (scope_action == "read" and source_kind in gated_per_object)
                or resource_permitted(self.request, self.user_access_control, resource, access_level, scope_action)
            )
        ]

    @staticmethod
    def _check_read_pipeline_logs(source_config: dict[str, Any]) -> bool:
        """Whether a stored logs check may have read pipeline logs. Its record holds the filters nested, or
        on older rows flat beside the condition. A record that names no services this way counts as one that did."""
        filters = source_config.get("filters", source_config)
        names = filters.get("serviceNames") if isinstance(filters, dict) else None
        if not names or not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            return True
        return bool(set(names) & PIPELINE_LOG_SERVICE_NAMES)

    def _pipeline_logs_hidden(self, source_kind: str, source_config: dict[str, Any]) -> bool:
        # A malformed config is refused by the source's own validation later.
        if source_kind != PlatformAlertConfigurationSourceKind.LOGS.value or not isinstance(source_config, dict):
            return False
        filters = source_config.get("filters")
        names = filters.get("serviceNames") if isinstance(filters, dict) else None
        if names is not None and not (isinstance(names, list) and all(isinstance(name, str) for name in names)):
            return False
        services = set(names or [])
        if services and not services & PIPELINE_LOG_SERVICE_NAMES:
            return False
        return bool(
            access_control_api.get_restricted_properties_with_group_type_index_for_team(
                team_id=self._canonical_team_id(), user=cast(User, self.request.user)
            )
        )

    def _require_pipeline_log_access(self, source_kind: str, source_config: dict[str, Any]) -> None:
        if self._pipeline_logs_hidden(source_kind, source_config):
            raise PermissionDenied(
                "Your property access permissions do not allow alerts on pipeline logs. "
                "Pick the services this alert watches, without PostHog pipeline services."
            )

    def _readable_source_kinds(self) -> list[str]:
        return self._source_kinds_with("viewer", "read")

    @cached_property
    def _writable_source_kinds(self) -> list[str]:
        return self._source_kinds_with("editor", "write")

    @cached_property
    def _reader(self) -> PlatformAlertReader:
        scopes = get_authenticator_scopes(getattr(self.request, "successful_authenticator", None))
        return PlatformAlertReader(
            user_id=cast(User, self.request.user).id, key_scopes=None if scopes is None else frozenset(scopes)
        )

    def _readable_configuration(self, team_id: int, configuration_id: UUID) -> PlatformAlertConfigurationView:
        current = platform_api.get_configuration(
            team_id=team_id,
            source_kinds=self._readable_source_kinds(),
            configuration_id=configuration_id,
            reader=self._reader,
        )
        if current is None:
            raise NotFound()
        return current

    def _writable_configuration(
        self, team_id: int, configuration_id: UUID, verb: str
    ) -> PlatformAlertConfigurationView:
        current = self._readable_configuration(team_id, configuration_id)
        spec = editable_source_configs().get(SourceKind(current.source_kind))
        if spec is not None and spec.read_only:
            raise Conflict(f"This alert is managed by the {current.source_kind} product. Change it there.")
        if current.source_kind not in self._writable_source_kinds:
            raise PermissionDenied(f"You cannot {verb} {current.source_kind} alerts.")
        return current

    def _checked_edit(
        self, source_kind: str, stored: PlatformAlertConfigurationEdit, fields: dict[str, Any]
    ) -> PlatformAlertConfigurationEdit:
        edited = replace(stored, **fields)
        # An edit form sends unchanged settings back, so compare values, not keys.
        changed = {name for name, value in fields.items() if not _same_value(getattr(stored, name), value)}
        if (edited.enabled and not stored.enabled) or changed - _NAME_AND_PAUSE_FIELDS:
            self._require_pipeline_log_access(source_kind, edited.source_config)
            self._require_pipeline_log_access(source_kind, stored.source_config)
        return edited

    def _edit(self, request: Request, pk: str, *, partial: bool) -> Response:
        configuration_id = serializers.UUIDField().run_validation(pk)
        team_id = self._canonical_team_id()
        current = self._writable_configuration(team_id, configuration_id, "edit")
        # Checked again under the row lock. Here it answers before the body is validated, so a caller
        # never fixes a body for an alert it can never write.
        if current.owner != PlatformAlertOwner.PLATFORM:
            raise Conflict(f"This alert is managed by the {current.source_kind} product. Edit it there.")
        # The edit schemas are a source's threshold settings, which an appearance alert does not have.
        if current.alert_kind != PlatformAlertKind.THRESHOLD:
            raise Conflict(f"{current.alert_kind} alerts cannot be edited through this API.")
        edit_serializer = edit_serializers().get(current.source_kind)
        if edit_serializer is None:
            raise Conflict(f"{current.source_kind} alerts cannot be edited through this API.")

        serializer = edit_serializer(data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        fields = dict(serializer.validated_data)
        if fields.pop("source_kind", current.source_kind) != current.source_kind:
            raise ValidationError({"source_kind": "The source kind of an alert cannot change."})
        # The schedule is written apart from the settings, so it is not part of the edit.
        check_interval_minutes = fields.pop("check_interval_minutes", None)

        try:
            updated = platform_api.update_configuration(
                team_id=team_id,
                source_kinds=self._writable_source_kinds,
                configuration_id=configuration_id,
                # A partial update names only the fields it changes. The rest keep what is stored.
                change=lambda stored: self._checked_edit(current.source_kind, stored, fields),
                check_interval_minutes=check_interval_minutes,
            )
        except PlatformAlertNotEditable as error:
            raise Conflict(str(error)) from error
        except InvalidPlatformAlertEdit as error:
            raise ValidationError({error.field_name: str(error)}) from error
        if updated is None:
            raise NotFound()
        return Response(self._serialized(updated))

    @extend_schema(
        request=PLATFORM_ALERT_CONFIGURATION_CREATE,
        responses=CREATE_RESPONSES,
        summary="Create an alert",
        description="Create an alert on the platform. The request body depends on source_kind, which picks the "
        "source product and the shape of source_config. The alert notifies nobody until a destination is added.",
    )
    def create(self, request: Request, **kwargs) -> Response:
        # The rows live on the project, so an alert made here would count the project's data rather
        # than the environment's that the URL names.
        if self.team.parent_team_id is not None:
            raise Conflict("This URL names an environment. Create its alerts on that environment's logs alerts page.")
        source_kind = request.data.get("source_kind") if isinstance(request.data, dict) else None
        if not isinstance(source_kind, str) or (create_serializer := create_serializers().get(source_kind)) is None:
            raise ValidationError(
                {"source_kind": f"Must be one of: {', '.join(sorted(create_serializers()))}."}, code="invalid_choice"
            )
        if source_kind not in self.open_source_kinds:
            raise self._flag_required(source_kind)
        # The kind comes from the body, so the source product's scope and access are checked here
        # rather than through `required_scopes`.
        if source_kind not in self._source_kinds_with("editor", "write"):
            raise PermissionDenied(f"You cannot create {source_kind} alerts.")
        self._check_rollout_flag(SourceKind(source_kind))

        serializer = create_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        fields = dict(serializer.validated_data)
        fields.pop("source_kind")
        self._require_pipeline_log_access(source_kind, fields["source_config"])
        try:
            created = platform_api.create_configuration(
                team_id=self._canonical_team_id(),
                source_kind=SourceKind(source_kind),
                edit=PlatformAlertConfigurationEdit(**fields),
                created_by_id=cast(User, request.user).id,
            )
        except PlatformAlertNotEditable as error:
            raise Conflict(str(error)) from error
        except InvalidPlatformAlertEdit as error:
            raise ValidationError({error.field_name: str(error)}) from error
        except PlatformAlertCreateRefused as error:
            raise ValidationError(str(error)) from error
        # Robust, so an analytics failure, such as a malformed Referer, cannot fail a create that committed.
        transaction.on_commit(lambda: self._track("created", created), robust=True)
        return Response(self._serialized(created), status=status.HTTP_201_CREATED)

    def _check_rollout_flag(self, source_kind: SourceKind) -> None:
        spec = editable_source_configs().get(source_kind)
        if spec is None or spec.rollout_flag is None:
            return
        if not self._flag_enabled(spec.rollout_flag):
            raise self._flag_required(source_kind.value)

    def _track(self, action: Literal["created", "deleted"], configuration: PlatformAlertConfigurationView) -> None:
        report_user_action(
            cast(User, self.request.user),
            f"alert {action}",
            {
                "alert_id": str(configuration.id),
                "alert_name": configuration.name,
                "config_type": "PlatformAlertConfiguration",
                "source_kind": configuration.source_kind,
                "legacy_configuration_id": str(configuration.legacy_configuration_id),
                "enabled": configuration.enabled,
            },
            team=self.team,
            request=self.request,
        )

    @extend_schema(
        request=PLATFORM_ALERT_CONFIGURATION_EDIT,
        responses=EDIT_RESPONSES,
        summary="Replace an alert's settings",
        description="Replace every setting of an alert the platform owns. source_kind must match the stored value.",
    )
    def update(self, request: Request, pk: str, **kwargs) -> Response:
        return self._edit(request, pk, partial=False)

    @extend_schema(
        request=PLATFORM_ALERT_CONFIGURATION_EDIT,
        responses=EDIT_RESPONSES,
        summary="Change an alert",
        description="Change some settings of an alert the platform owns. Settings left out keep their stored value. "
        "A source_kind that is sent must match the stored value.",
    )
    def partial_update(self, request: Request, pk: str, **kwargs) -> Response:
        return self._edit(request, pk, partial=True)

    @extend_schema(
        summary="Delete an alert",
        description="Delete an alert the platform owns, with its destinations.",
        responses={
            204: OpenApiResponse(description="The alert, its source's own row and its destinations are deleted."),
            403: OpenApiResponse(description="The caller cannot write alerts of this source kind."),
            404: OpenApiResponse(description="No alert with this id that the caller can read."),
            409: OpenApiResponse(description="The source product owns this alert, so only its own API deletes it."),
        },
    )
    def destroy(self, request: Request, pk: str, **kwargs) -> Response:
        configuration_id = serializers.UUIDField().run_validation(pk)
        team_id = self._canonical_team_id()
        current = self._writable_configuration(team_id, configuration_id, "delete")
        # Checked again by the delete, under the source row's lock.
        if current.owner != PlatformAlertOwner.PLATFORM:
            raise Conflict(f"This alert is managed by the {current.source_kind} product. Delete it there.")
        self._require_pipeline_log_access(current.source_kind, current.source_config)
        try:
            deleted = platform_api.delete_configuration(
                team_id=team_id, source_kinds=self._writable_source_kinds, configuration_id=configuration_id
            )
        except PlatformAlertNotEditable as error:
            raise Conflict(str(error)) from error
        if not deleted:
            raise NotFound()
        transaction.on_commit(lambda: self._track("deleted", current), robust=True)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(
        PlatformAlertGroupSnoozeSerializer,
        responses={
            200: PlatformAlertSerializer,
            400: OpenApiResponse(description="The time is not in the future, or the alert is not grouped."),
            403: OpenApiResponse(description="The caller cannot write alerts of this source kind."),
            404: OpenApiResponse(
                description="No alert with this id that the caller can read, or no group with this key."
            ),
            409: OpenApiResponse(description="The source product owns this alert, so only its own API changes it."),
        },
        summary="Snooze one group of a grouped alert",
    )
    @action(detail=True, methods=["post"], required_scopes=["alert:write"])
    def snooze_group(self, request: ValidatedRequest, pk: str, **kwargs) -> Response:
        configuration_id = serializers.UUIDField().run_validation(pk)
        team_id = self._canonical_team_id()
        self._writable_configuration(team_id, configuration_id, "snooze")
        grouping_key = request.validated_data["grouping_key"]
        snooze_until = request.validated_data["snooze_until"]
        try:
            with transaction.atomic():
                locked = platform_api.get_configuration(
                    team_id=team_id,
                    source_kinds=self._writable_source_kinds,
                    configuration_id=configuration_id,
                    lock=True,
                )
                if locked is None:
                    raise NotFound()
                # Mutes change only under this lock. A group's mute reads as the later of its own and the alert's.
                snoozed_until = next(
                    (alert.snooze_until for alert in locked.alerts if alert.grouping_key == grouping_key), None
                )
                now = timezone.now()
                alert_snoozed = locked.snooze_until is not None and locked.snooze_until > now
                # Ending a mute early sends the group's messages again, like turning the alert on. While the whole
                # alert's snooze outlasts the group's mute, the group stays silent whatever its own mute says.
                if (
                    snoozed_until is not None
                    and snoozed_until > now
                    and (snooze_until is None or snooze_until < snoozed_until)
                    and not (alert_snoozed and locked.snooze_until >= snoozed_until)
                ):
                    self._require_pipeline_log_access(locked.source_kind, locked.source_config)
                group = platform_api.snooze_group(
                    team_id=team_id,
                    source_kinds=self._writable_source_kinds,
                    configuration_id=configuration_id,
                    grouping_key=grouping_key,
                    snooze_until=snooze_until,
                )
        except PlatformAlertNotEditable as error:
            raise Conflict(str(error)) from error
        except UnknownPlatformAlertGroup as error:
            raise NotFound(
                "This alert has no group with that key. A group that stays quiet is removed, so refresh the "
                "alert to see its current groups."
            ) from error
        except InvalidPlatformAlertEdit as error:
            raise ValidationError({error.field_name: str(error)}) from error
        if group is None:
            raise NotFound()
        return Response(PlatformAlertSerializer(group).data)

    @validated_request(
        PlatformAlertSnoozeSerializer,
        responses={
            200: PlatformAlertConfigurationSerializer,
            400: OpenApiResponse(description="The time is not in the future, or is more than 30 days away."),
            403: OpenApiResponse(description="The caller cannot write alerts of this source kind."),
            404: OpenApiResponse(description="No alert with this id that the caller can read."),
            409: OpenApiResponse(description="The source product owns this alert, so only its own API changes it."),
        },
        summary="Snooze a whole alert",
    )
    @action(detail=True, methods=["post"], required_scopes=["alert:write"])
    def snooze(self, request: ValidatedRequest, pk: str, **kwargs) -> Response:
        configuration_id = serializers.UUIDField().run_validation(pk)
        team_id = self._canonical_team_id()
        current = self._writable_configuration(team_id, configuration_id, "snooze")
        if current.owner != PlatformAlertOwner.PLATFORM:
            raise Conflict(f"This alert is managed by the {current.source_kind} product. Snooze it there.")
        snooze_until = request.validated_data["snooze_until"]
        now = timezone.now()
        if snooze_until is not None and snooze_until <= now:
            raise ValidationError({"snooze_until": "Pick a time in the future, or send null to unsnooze."})
        if snooze_until is not None and snooze_until > now + MAX_ALERT_SNOOZE:
            raise ValidationError({"snooze_until": f"An alert can be snoozed for up to {MAX_ALERT_SNOOZE.days} days."})

        def change(stored: PlatformAlertConfigurationEdit) -> PlatformAlertConfigurationEdit:
            # The row is locked here, so this read sees any snooze another member just set.
            snoozed_until = self._readable_configuration(team_id, configuration_id).snooze_until
            # Ending a snooze early restarts the checks, like turning the alert on.
            if (
                snoozed_until is not None
                and snoozed_until > timezone.now()
                and (snooze_until is None or snooze_until < snoozed_until)
            ):
                self._require_pipeline_log_access(current.source_kind, stored.source_config)
            return stored

        try:
            updated = platform_api.update_configuration(
                team_id=team_id,
                source_kinds=self._writable_source_kinds,
                configuration_id=configuration_id,
                change=change,
                snooze_until=snooze_until,
                snooze_changed=True,
            )
        except PlatformAlertNotEditable as error:
            raise Conflict(str(error)) from error
        except InvalidPlatformAlertEdit as error:
            raise ValidationError({error.field_name: str(error)}) from error
        if updated is None:
            raise NotFound()
        return Response(self._serialized(updated))

    @extend_schema(
        request=None,
        responses={
            200: PlatformAlertConfigurationSerializer,
            400: OpenApiResponse(description="The alert is not broken."),
            403: OpenApiResponse(description="The caller cannot write alerts of this source kind."),
            404: OpenApiResponse(description="No alert with this id that the caller can read."),
            409: OpenApiResponse(description="The source product owns this alert, so only its own API resets it."),
        },
        summary="Reset a broken alert",
        description="Clears a broken alert's failure count so it is checked again.",
    )
    @action(detail=True, methods=["post"], required_scopes=["alert:write"])
    def reset(self, request: Request, pk: str, **kwargs) -> Response:
        configuration_id = serializers.UUIDField().run_validation(pk)
        team_id = self._canonical_team_id()
        current = self._writable_configuration(team_id, configuration_id, "reset")
        if current.owner != PlatformAlertOwner.PLATFORM:
            raise Conflict(f"This alert is managed by the {current.source_kind} product. Reset it there.")
        # The facade looks an alert up by its public id, which a migrated copy keeps from its source row.
        public_id = current.legacy_configuration_id or current.id
        with transaction.atomic():
            locked = platform_api.get_configuration(
                team_id=team_id, source_kinds=self._writable_source_kinds, configuration_id=configuration_id, lock=True
            )
            if locked is None:
                raise NotFound()
            # A reset restarts the checks, like turning the alert on.
            self._require_pipeline_log_access(locked.source_kind, locked.source_config)
            cleared = platform_api.reset_broken(team_id=team_id, public_id=public_id, at=timezone.now())
        if cleared is None:
            raise ValidationError({"state": "Only broken alerts can be reset."})
        # The reset writes only runtime fields, which the model's own activity signal leaves out.
        log_activity(
            organization_id=self.team.organization_id,
            team_id=team_id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=configuration_id,
            scope="PlatformAlertConfiguration",
            activity="reset",
            detail=Detail(
                name=current.name,
                changes=[
                    Change(
                        type="PlatformAlertConfiguration",
                        action="changed",
                        field="check_status",
                        before="broken",
                        after="ok",
                    ),
                    Change(
                        type="PlatformAlertConfiguration",
                        action="changed",
                        field="consecutive_failures",
                        before=cleared,
                        after=0,
                    ),
                ],
            ),
        )
        return Response(self._serialized(self._readable_configuration(team_id, configuration_id)))

    @extend_schema(
        parameters=[PlatformAlertEventsQuerySerializer],
        responses={
            200: PlatformAlertEventSerializer(many=True),
            404: OpenApiResponse(description="No alert with this id that the caller can read."),
        },
        summary="List an alert's history",
        description=(
            "The alert's history over the past 30 days, newest first: checks that moved its state or failed, "
            "and the changes people made to it. Checks that changed nothing are left out."
        ),
    )
    @action(detail=True, methods=["get"], url_path="events", pagination_class=None)
    def events(self, request: Request, pk: str, **kwargs) -> Response:
        query = PlatformAlertEventsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        limit = query.validated_data["limit"]
        configuration_id = serializers.UUIDField().run_validation(pk)
        team_id = self._canonical_team_id()
        current = self._readable_configuration(team_id, configuration_id)
        # Checks count every log, so a member who cannot see pipeline logs gets the state changes without the
        # values. A check with no record of what it read counts as one that read them.
        restricted = self._pipeline_logs_hidden(current.source_kind, {})
        read = platform_api.alert_events(
            team_id=team_id, configuration_id=configuration_id, since=timezone.now() - EVENTS_LOOKBACK, limit=limit
        )
        events: list[dict[str, Any]] = [
            *(
                {
                    "occurred_at": check.occurred_at,
                    "kind": PlatformAlertEventKind.CHECK,
                    "previous_state": check.previous_state,
                    "state": check.state,
                    "value": None
                    if restricted and self._check_read_pipeline_logs(check.source_config)
                    else check.value,
                    "error_message": check.error_message,
                    "grouping_key": check.grouping_key,
                    "condition": check.condition,
                }
                for check in read.checks.events
            ),
            *(
                {
                    "occurred_at": change.occurred_at,
                    "kind": change.kind.value,
                    "previous_state": change.previous_state,
                    "state": change.state,
                    "value": None,
                    "error_message": None,
                    "grouping_key": "",
                    "condition": {},
                }
                for change in read.changes.changes
            ),
        ]
        events.sort(key=lambda event: event["occurred_at"], reverse=True)
        return Response(PlatformAlertEventSerializer(events[:limit], many=True).data)

    def _destination_configuration(self, pk: str, *, write: bool) -> PlatformAlertConfigurationView:
        configuration_id = serializers.UUIDField().run_validation(pk)
        team_id = self._canonical_team_id()
        current = (
            self._writable_configuration(team_id, configuration_id, "change destinations of")
            if write
            else self._readable_configuration(team_id, configuration_id)
        )
        spec = editable_source_configs().get(SourceKind(current.source_kind))
        # Only a kind the platform creates natively keeps its destinations as `AlertDestination` rows.
        # Every other kind's destinations belong to its source product.
        if (
            current.owner != PlatformAlertOwner.PLATFORM
            or spec is None
            or spec.native is None
            or not spec.native.platform_destinations
        ):
            raise Conflict(f"The destinations of {current.source_kind} alerts are managed by that product.")
        return current

    @extend_schema(
        responses={
            200: PlatformAlertDestinationSerializer(many=True),
            404: OpenApiResponse(description="No alert with this id that the caller can read."),
            409: OpenApiResponse(description="The alert's source product manages its destinations."),
        },
        description="List the notification destinations of an alert.",
    )
    @action(detail=True, methods=["GET"], url_path="destinations", pagination_class=None)
    def destinations(self, request: Request, pk: str, **kwargs: Any) -> Response:
        configuration = self._destination_configuration(pk, write=False)
        destinations = platform_api.list_alert_destinations(
            team_id=self._canonical_team_id(), configuration_id=configuration.id
        )
        return Response(
            PlatformAlertDestinationSerializer([serialized_destination(d) for d in destinations], many=True).data
        )

    @extend_schema(
        request=PlatformAlertCreateDestinationSerializer,
        responses={
            201: PlatformAlertDestinationSerializer,
            400: OpenApiResponse(description="The destination settings are invalid."),
            403: OpenApiResponse(description="The caller cannot write alerts of this source kind."),
            404: OpenApiResponse(description="No alert with this id that the caller can read."),
            409: OpenApiResponse(description="The alert's source product manages its destinations."),
        },
        description=(
            "Add a notification destination to an alert. It hears the transitions in `event_kinds`. "
            "A PagerDuty destination opens an incident when the alert fires and resolves it when the alert resolves."
        ),
    )
    @destinations.mapping.post
    def create_destination(self, request: Request, pk: str, **kwargs: Any) -> Response:
        configuration = self._destination_configuration(pk, write=True)
        team_id = self._canonical_team_id()
        serializer = PlatformAlertCreateDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = cast(AlertDestinationData, serializer.validated_data["data"])
        event_kinds: tuple[AlertEventKind, ...] = serializer.validated_data["event_kinds"]
        check_slack_workspace(team_id, data)
        try:
            with transaction.atomic():
                # The alert's row stays locked until the destinations commit. A delete that got there
                # first leaves no row, and one that comes later waits, then removes these destinations too.
                if (
                    platform_api.get_configuration(
                        team_id=team_id,
                        source_kinds=self._writable_source_kinds,
                        configuration_id=configuration.id,
                        lock=True,
                    )
                    is None
                ):
                    raise NotFound()
                # Each destination is another message every time the alert fires, so one alert has only a few.
                existing = platform_api.list_alert_destinations(team_id=team_id, configuration_id=configuration.id)
                if len(existing) >= MAX_DESTINATIONS_PER_ALERT:
                    raise ValidationError(
                        f"This alert already has {MAX_DESTINATIONS_PER_ALERT} destinations. Remove one to add another."
                    )
                (created,) = platform_api.create_alert_destinations(
                    team_id=team_id,
                    configuration_id=configuration.id,
                    destinations=(NewAlertDestination(data=data, event_kinds=event_kinds),),
                )
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)

        self._log_destination_activity(configuration, "created", {created.id: data["type"]})
        # Robust, so an analytics failure, such as a malformed Referer, cannot fail a create that committed.
        transaction.on_commit(
            lambda: self._track_destination(
                "created",
                configuration,
                {"type": data["type"], "event_kinds": [kind.value for kind in event_kinds]},
            ),
            robust=True,
        )
        return Response(
            PlatformAlertDestinationSerializer(serialized_destination(created)).data, status=status.HTTP_201_CREATED
        )

    @extend_schema(
        request=PlatformAlertDeleteDestinationSerializer,
        responses={
            204: OpenApiResponse(description="The destinations are deleted. An ID of another alert is ignored."),
            403: OpenApiResponse(description="The caller cannot write alerts of this source kind."),
            404: OpenApiResponse(description="No alert with this id that the caller can read."),
            409: OpenApiResponse(
                description="The alert's source product manages its destinations, or a PagerDuty destination "
                "has an open incident."
            ),
        },
        description="Delete notification destinations of an alert.",
    )
    @action(detail=True, methods=["POST"], url_path="destinations/delete")
    def delete_destination(self, request: Request, pk: str, **kwargs: Any) -> Response:
        configuration = self._destination_configuration(pk, write=True)
        serializer = PlatformAlertDeleteDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        destination_ids: list[UUID] = serializer.validated_data["destination_ids"]
        # The resolve for an open incident goes to the destinations that remain when the firing ends,
        # so a removed incident manager would keep its incident open for good.
        if any(alert.state == PlatformAlertState.FIRING.value for alert in configuration.alerts) and any(
            destination.id in destination_ids
            and destination.enabled
            and destination.data["type"] == DestinationType.PAGERDUTY
            for destination in platform_api.list_alert_destinations(
                team_id=self._canonical_team_id(), configuration_id=configuration.id
            )
        ):
            raise Conflict("This PagerDuty destination has an open incident. Remove it once the alert resolves.")
        deleted = platform_api.delete_alert_destinations(
            team_id=self._canonical_team_id(), configuration_id=configuration.id, destination_ids=destination_ids
        )
        self._log_destination_activity(configuration, "deleted", deleted)
        transaction.on_commit(
            lambda: self._track_destination("deleted", configuration, {"count": len(deleted)}), robust=True
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _log_destination_activity(
        self,
        configuration: PlatformAlertConfigurationView,
        action: Literal["created", "deleted"],
        destination_types: Mapping[UUID, str],
    ) -> None:
        # The model's activity diff leaves destinations out, so their changes are logged here. The entry
        # names each destination by id and type only, because its data holds webhook URLs and routing keys.
        summaries = [
            {"id": str(destination_id), "type": destination_type}
            for destination_id, destination_type in destination_types.items()
        ]
        if not summaries:
            return
        log_activity(
            organization_id=self.team.organization_id,
            team_id=self._canonical_team_id(),
            user=cast(User, self.request.user),
            was_impersonated=is_impersonated(self.request),
            item_id=configuration.id,
            scope="PlatformAlertConfiguration",
            activity="updated",
            detail=Detail(
                name=configuration.name,
                changes=[
                    Change(
                        type="PlatformAlertConfiguration",
                        action=action,
                        field="destinations",
                        before=summary if action == "deleted" else None,
                        after=summary if action == "created" else None,
                    )
                    for summary in summaries
                ],
            ),
        )

    def _track_destination(
        self,
        action: Literal["created", "deleted"],
        configuration: PlatformAlertConfigurationView,
        properties: dict[str, Any],
    ) -> None:
        report_user_action(
            cast(User, self.request.user),
            f"alert destination {action}",
            {"alert_id": str(configuration.id), "source_kind": configuration.source_kind, **properties},
            team=self.team,
            request=self.request,
        )

    @extend_schema(
        parameters=[PlatformAlertConfigurationListQuerySerializer],
        summary="List alerts",
        description="List the alerts of the project that the caller can read.",
    )
    def list(self, request: Request, **kwargs) -> Response:
        query = PlatformAlertConfigurationListQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        paginator = cast(PrecountedLimitOffsetPagination, self.paginator)
        limit = paginator.get_limit(request)
        assert limit is not None
        source_kinds = self._readable_source_kinds()
        if (source_kind := query.validated_data.get("source_kind")) is not None:
            source_kinds = [kind for kind in source_kinds if kind == source_kind]
        page = platform_api.list_configurations(
            team_id=self._canonical_team_id(),
            source_kinds=source_kinds,
            limit=limit,
            offset=paginator.get_offset(request),
            legacy_configuration_id=query.validated_data.get("legacy_configuration_id"),
            created_by_uuid=query.validated_data.get("created_by"),
            reader=self._reader,
        )
        paginator.set_count(page.total)
        configurations = self.paginate_queryset(page.configurations) or []
        extras = list_extras(team_id=self._canonical_team_id(), configurations=configurations)
        return self.get_paginated_response(
            PlatformAlertConfigurationSerializer(configurations, many=True, context={"extras": extras}).data
        )

    @extend_schema(
        summary="Count alerts for each filter value",
        description="How many alerts are of each source kind, as `source_kind` filters on it. "
        "The counts cover every alert the caller can read, and no filter narrows them.",
        responses={200: PlatformAlertFacetsSerializer},
    )
    @action(detail=False, methods=["get"], url_path="facets", pagination_class=None)
    def facets(self, request: Request, **kwargs) -> Response:
        facets = platform_api.configuration_facets(
            team_id=self._canonical_team_id(), source_kinds=self._readable_source_kinds(), reader=self._reader
        )
        return Response(PlatformAlertFacetsSerializer(facets).data)

    @extend_schema(
        summary="Get an alert",
        description="Get one alert with the runtime state of each of its groups.",
        responses={
            200: PlatformAlertConfigurationSerializer,
            404: OpenApiResponse(description="No alert with this id that the caller can read."),
        },
    )
    def retrieve(self, request: Request, pk: str, **kwargs) -> Response:
        # The route accepts any non-slash value, and an unparseable one reaching the UUID filter
        # raises rather than missing, which would answer a bad id with a 500.
        configuration = self._readable_configuration(
            self._canonical_team_id(), serializers.UUIDField().run_validation(pk)
        )
        return Response(self._serialized(configuration))
