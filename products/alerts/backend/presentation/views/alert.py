import copy
import json
import uuid
import builtins
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import reduce
from operator import or_
from typing import Annotated, Any, Final, cast
from zoneinfo import ZoneInfo

from django.db import models, transaction
from django.db.models import Manager, OuterRef, Prefetch, Q, QuerySet, Subquery, Value
from django.http import Http404
from django.utils import timezone

import pydantic
import posthoganalytics
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, OpenApiTypes, extend_schema, extend_schema_view
from pydantic import (
    Field as PydanticField,
    RootModel,
)
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.schema import (
    AlertCalculationInterval,
    AlertCondition,
    DetectorConfig,
    DetectorType,
    FunnelsAlertConfig,
    HogQLAlertConfig,
    InsightThreshold,
    LLMDetectorModel,
    MetricsAlertConfig,
    NodeKind,
    TrendsAlertConfig,
)

from posthog.api.documentation import extend_schema_field
from posthog.api.fields import OptionalBooleanField
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.scoped_related_fields import TeamScopedPrimaryKeyRelatedField
from posthog.api.shared import SearchMatchTypeSerializerMixin, UserBasicSerializer
from posthog.dataclasses import frozen
from posthog.email import is_email_available
from posthog.event_usage import get_event_source, get_request_analytics_properties
from posthog.exceptions import InsufficientScope, as_drf_validation_error
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.helpers.trigram_search import (
    MAX_SEARCH_LENGTH,
    NAME_FIELD,
    apply_trigram_search,
    drop_similar_when_exact_exists,
)
from posthog.integrations import IntegrationManager
from posthog.models import User
from posthog.models.activity_logging.model_activity import get_was_impersonated
from posthog.models.tag import tagify
from posthog.models.tagged_item import TaggedItem
from posthog.permissions import get_authenticator_scopes, scopes_missing_after_legacy_fallback
from posthog.query_creator_access import (
    CreatorLeftOrganizationError,
    assert_creator_can_run,
    describe_owner_unavailable,
    owner_unavailable_code,
)
from posthog.rate_limit import (
    AlertLLMSimulationBurstThrottle,
    AlertLLMSimulationDailyThrottle,
    AlertLLMSimulationSustainedThrottle,
    AlertTestDeliveryThrottle,
    BurstRateThrottle,
    SustainedRateThrottle,
)
from posthog.resource_limits import LimitKey, check_count_limit
from posthog.schema_migrations.upgrade_manager import upgrade_insight
from posthog.tasks.alerts.detector import MAX_DETECTOR_BREAKDOWN_VALUES
from posthog.tasks.alerts.schedule_restriction import validate_and_normalize_schedule_restriction
from posthog.tasks.alerts.utils import (
    next_check_at_after_schedule_restriction_change,
    send_test_alert_email,
    trigger_alert_hog_functions,
)
from posthog.utils import relative_date_parse

from products.access_control.backend.facade.user_access_control import UserAccessControl, UserAccessControlError
from products.alerts.backend.evaluation.contract import AlertExtractionError
from products.alerts.backend.evaluation.detector import simulate_detector_on_insight
from products.alerts.backend.facade.api import (
    DETECTOR_PAUSED_ERROR_CODES,
    DETECTOR_UNAVAILABLE_ERROR_CODES,
    ForecastDetectorUnavailableError,
    LLMAlertWrite,
    LLMDetectorError,
    LLMDetectorPausedError,
    LLMDetectorUnavailableError,
    admit_llm_alert_write,
    calls_ai_gateway,
    forecast_detector_access_error,
    forecast_rule,
    key_scopes_lack_metrics,
    llm_detector_access_error,
    take_alert_ownership,
    validate_alert_write,
)
from products.alerts.backend.facade.contracts import (
    INSIGHT_ALERT_DESTINATION_EVENT_IDS,
    INSIGHT_ALERT_DESTINATION_TYPES,
    INSIGHT_ALERT_EVENT_IDS,
    INSIGHT_ALERT_INCIDENT_OPENED_EVENT,
    INSIGHT_ALERT_URL_DESTINATION_TYPES,
    AlertWriteRefused,
    MovedAlertCheck,
    MovedAlertCheckPage,
    MovedAlertHistoryUnavailable,
    NewAlertThreshold,
    PlatformCannotOwn,
)
from products.alerts.backend.facade.destinations import (
    MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
    MAX_DESTINATIONS_PER_ALERT,
    active_alert_destination_counts,
    build_insight_alert_pagerduty_configs,
    build_insight_alert_slack_config,
    build_insight_alert_url_config,
    count_active_alert_destinations,
    create_alert_destination_hog_functions,
    customize_source_destination,
    customized_alert_destination_ids,
    list_alert_destination_groups,
    log_destination_changes,
    owned_alert_destination_ids,
    redact_destination_data,
    reset_source_destination,
    soft_delete_alert_destinations,
    validate_destination_data,
)
from products.alerts.backend.facade.evaluation import DelayedEvaluationUnavailable, validate_evaluation_delay
from products.alerts.backend.facade.platform import (
    close_moved_alert_firings,
    create_native_alert,
    creates_native_alert,
    delete_alert_destinations_and_copy,
    delete_native_insight_alert,
    hand_over_new_alert,
    moved_alert_check_page,
    moved_alert_fired_checks,
    moved_alert_settings,
    moved_alert_statuses,
    native_insight_alert_ids_by_insight,
    native_insight_alert_matches,
    native_insight_alert_views,
    platform_subscriber_ids,
    platform_takes_new_alert_with,
    queue_delivery_test,
    rowless_insight_alert_view,
    set_moved_alert_subscribers,
    set_native_subscribers,
    subscribers_with_insight_access,
    sync_alert_subscriber_destinations,
    write_moved_alert_edit,
    write_native_alert_edit,
)
from products.alerts.backend.insight_alert_state_machine import (
    apply_disable,
    apply_enable,
    apply_platform_state,
    apply_snooze,
    apply_threshold_change,
    apply_unsnooze,
)
from products.alerts.backend.models.alert import (
    METRICS_INSIGHT_QUERY_FILTER,
    AlertCheck,
    AlertConfiguration,
    AlertSubscription,
    Threshold,
)
from products.alerts_platform.backend.facade.api import (
    delete_source_destination_rows,
    list_source_destinations,
    lock_source_configuration,
    owned_copies_by_legacy_id,
    record_managed_request,
    record_source_destination,
    redact_destination_data as redact_platform_destination_data,
    standalone_destination_counts,
    validate_destination_data as validate_platform_destination_data,
)
from products.alerts_platform.backend.facade.contracts import (
    DEFAULT_PAGERDUTY_REGION,
    DEFAULT_PAGERDUTY_SEVERITY,
    MANAGED_READ_HEADER,
    MANAGED_VIA_HELP,
    SOURCE_CONDITION_KEY,
    AlertDestinationConfig,
    AlertDestinationData,
    AlertDestinationValidationError,
    AlertEventKind,
    DestinationType,
    InvalidPlatformAlertEdit,
    NativeConfigurationMatch,
    PagerDutyRegion,
    PagerDutySeverity,
    PlatformAlertCreateRefused,
    SourceKind,
    StoredAlertDestination,
)
from products.alerts_platform.backend.facade.delivery import (
    delivery_test_destination_ids,
    has_legacy_webhook_body,
    keeps_legacy_webhook_body,
)
from products.alerts_platform.backend.facade.enums import ManagedClient, PlatformAlertOwner
from products.alerts_platform.backend.facade.scheduling import validate_and_normalize_schedule_start_time
from products.alerts_platform.backend.presentation.views.schedule_restriction import ScheduleRestrictionField
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource as AuthorizationResource
from products.authorization.backend.facade.enums import (
    Action as AuthorizationAction,
    ResourceType,
)
from products.product_analytics.backend.facade.api import lock_insight_for_evaluation
from products.product_analytics.backend.facade.models import Insight, resolve_insight_by_id_or_short_id


def _validate_interval_entitlement(
    *,
    calculation_interval: str | AlertCalculationInterval | None,
    organization,
) -> None:
    if error := AlertConfiguration.interval_entitlement_error(
        calculation_interval=calculation_interval,
        organization=organization,
    ):
        raise ValidationError({"calculation_interval": [error]})


def _reject_deleted_insight(insight: Insight) -> None:
    # The insight lock holds a soft-deleted row too, and the scheduler never runs an alert on
    # one, so a save that raced the deletion must not report success.
    if insight.deleted:
        raise ValidationError({"insight": ["This insight was deleted. Pick another insight."]})


def _require_insight_viewer_access(context: dict[str, Any], insight: Insight) -> None:
    # Team scoping alone doesn't gate per-object insight access controls, so require viewer access
    # explicitly — alert write/simulate access must not expose a restricted insight's results.
    if not context["view"].user_access_control.check_access_level_for_object(insight, "viewer"):
        raise ValidationError("Viewer access to this insight is required.")


@extend_schema_field(InsightThreshold)  # type: ignore[arg-type]
class ThresholdConfigurationField(serializers.JSONField):
    pass


@extend_schema_field(AlertCondition)  # type: ignore[arg-type]
class AlertConditionField(serializers.JSONField):
    pass


_MANAGED_CLIENT_SOURCES: Final = frozenset(client.value for client in ManagedClient)


class LLMDetectorUnavailable(APIException):
    # The preview makes a live model call. Without this a model outage surfaces as a bare
    # 500 on the button, indistinguishable from a bug in the simulation itself.
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "The AI detector could not reach the model. Try the preview again in a moment."
    default_code = "llm_detector_unavailable"


FORECAST_PREVIEW_UNAVAILABLE_MESSAGE = (
    "The forecast detector could not reach the forecast service. Try the preview again in a moment."
)


MAX_DETECTOR_INSTRUCTIONS_CHARS = 2000
LLM_DETECTOR_MODEL_CHOICES = tuple(model.value for model in LLMDetectorModel)


def _as_number(value: Any) -> int | float | None:
    """The value when it is a JSON number; bool is not one."""
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _detector_types(detector_config: Any) -> set[str]:
    """Every detector type named in a config, flattening an ensemble's sub-detectors."""
    if not isinstance(detector_config, dict):
        return set()
    # Runs on the raw request body, so a type can be any JSON value. Only strings are
    # detector names; anything else is left for schema validation to reject as a 400.
    candidates = [detector_config.get("type")]
    detectors = detector_config.get("detectors")
    for sub in detectors if isinstance(detectors, list) else []:
        if isinstance(sub, dict):
            candidates.append(sub.get("type"))
    return {candidate for candidate in candidates if isinstance(candidate, str) and candidate}


def _enforce_llm_detector_rules(detector_config: Any) -> None:
    """Gate and constrain the AI detector, shared by create/update and simulate.

    Runs on the raw config before schema validation, so each rule can explain itself
    instead of collapsing into the generic "Invalid detector configuration."
    """
    if not isinstance(detector_config, dict) or DetectorType.LLM.value not in _detector_types(detector_config):
        return

    if detector_config.get("type") != DetectorType.LLM.value:
        # Every check of an ensemble scores every sub-detector, so one AI sub-detector
        # makes a model call on every check of that alert. Worth having, but not before
        # there is a budget model for it.
        raise ValidationError("The AI detector cannot be combined with other detectors yet.")

    if detector_config.get("preprocessing"):
        raise ValidationError(
            "The AI detector reads the series as it is, so it cannot use preprocessing. "
            "Differencing or smoothing would hide the shape it is meant to judge."
        )

    model = detector_config.get("model")
    if model is not None and model not in LLM_DETECTOR_MODEL_CHOICES:
        raise ValidationError(f"The AI detector can use one of these models: {', '.join(LLM_DETECTOR_MODEL_CHOICES)}.")

    instructions = detector_config.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str):
            raise ValidationError("Instructions for the AI detector must be text.")
        if len(instructions) > MAX_DETECTOR_INSTRUCTIONS_CHARS:
            raise ValidationError(
                f"Instructions for the AI detector must be {MAX_DETECTOR_INSTRUCTIONS_CHARS} characters or fewer."
            )


def _enforce_forecast_detector_rules(detector_config: Any) -> None:
    """Constrain the forecast detector on the raw config, so each rule can explain itself instead of
    collapsing into the generic "Invalid detector configuration."

    Its rollout runs in create and update through ``admit_llm_alert_write``.
    """
    if not isinstance(detector_config, dict) or DetectorType.FORECAST.value not in _detector_types(detector_config):
        return
    if detector_config.get("type") != DetectorType.FORECAST.value:
        raise ValidationError("The forecast detector cannot be combined with other detectors.")
    if detector_config.get("preprocessing"):
        raise ValidationError("The forecast detector reads the series as it is, so it cannot use preprocessing.")
    try:
        forecast_rule(detector_config)
    except ValueError as error:
        raise ValidationError(str(error)) from error


def _enforce_llm_feature_access(context: dict[str, Any], detector_config: Any) -> None:
    """Refuse an AI preview the requester cannot use."""
    if DetectorType.LLM.value not in _detector_types(detector_config):
        return
    user = context["request"].user
    try:
        error = llm_detector_access_error(distinct_id=str(user.distinct_id), organization=context["get_organization"]())
    except LLMDetectorUnavailableError as unavailable_error:
        raise LLMDetectorUnavailable(str(unavailable_error)) from unavailable_error
    if error:
        raise ValidationError(error)


def _enforce_forecast_feature_access(context: dict[str, Any], detector_config: Any) -> None:
    """Refuse a forecast preview the person asking cannot use. Saved alerts go through
    ``admit_llm_alert_write`` instead, which checks the alert's creator."""
    if DetectorType.FORECAST.value not in _detector_types(detector_config):
        return
    user = context["request"].user
    try:
        error = forecast_detector_access_error(
            distinct_id=str(user.distinct_id), organization=context["get_organization"]()
        )
    except LLMDetectorUnavailableError as unavailable_error:
        raise LLMDetectorUnavailable(str(unavailable_error)) from unavailable_error
    if error:
        raise ValidationError(error)


def _normalize_llm_detector_config(detector_config: Any) -> Any:
    """Store the author's instructions stripped, and drop them when they are only whitespace."""
    if not isinstance(detector_config, dict) or detector_config.get("type") != DetectorType.LLM.value:
        return detector_config
    instructions = detector_config.get("instructions")
    if not isinstance(instructions, str):
        return detector_config
    stripped = instructions.strip()
    return {**detector_config, "instructions": stripped or None}


# Parameter ranges: (min, max, name)
_DETECTOR_PARAM_RANGES: dict[str, tuple[float, float, str]] = {
    "threshold": (0.0, 1.0, "Sensitivity threshold"),
    "window": (5, 1000, "Window size"),
    "n_estimators": (10, 500, "Number of trees"),
    "n_neighbors": (1, 50, "Number of neighbors"),
    "n_bins": (5, 50, "Number of bins"),
    "multiplier": (0.5, 10.0, "IQR multiplier"),
    "training_offset_n": (1, 500, "Training offset"),
}


def _validate_detector_params(config: dict) -> None:
    """Validate detector parameter ranges match frontend constraints.

    Runs on the raw config before schema validation, so the message can name the field and
    its range: the schema carries the same bounds, but its rejection is the generic one. A
    value of the wrong type is left for the schema.
    """
    for param, (min_val, max_val, label) in _DETECTOR_PARAM_RANGES.items():
        val = _as_number(config.get(param))
        if val is not None and (val < min_val or val > max_val):
            raise ValidationError(f"{label} must be between {min_val} and {max_val}.")

    preprocessing = config.get("preprocessing")
    if preprocessing and isinstance(preprocessing, dict):
        smooth_n = _as_number(preprocessing.get("smooth_n"))
        if smooth_n is not None and (smooth_n < 0 or smooth_n > 30):
            raise ValidationError("Smoothing window must be between 0 and 30.")
        lags_n = _as_number(preprocessing.get("lags_n"))
        if lags_n is not None and (lags_n < 0 or lags_n > 10):
            raise ValidationError("Lag features must be between 0 and 10.")


def _validate_detector_config(value: Any) -> Any:
    """The detector-config validation shared by the alert and simulate serializers.

    Returns the schema-normalized config.
    """
    _enforce_llm_detector_rules(value)
    _enforce_forecast_detector_rules(value)
    value = _normalize_llm_detector_config(value)
    if isinstance(value, dict):
        sub_detectors = value.get("detectors")
        for config in [value, *(sub_detectors if isinstance(sub_detectors, list) else [])]:
            if isinstance(config, dict):
                _validate_detector_params(config)

    try:
        validated = DetectorConfig.model_validate(value)
    except pydantic.ValidationError:
        raise ValidationError("Invalid detector configuration.")

    root = validated.root if hasattr(validated, "root") else validated
    if getattr(root, "type", None) == "ensemble" and hasattr(root, "detectors") and len(root.detectors) < 2:
        raise ValidationError("Ensemble detector requires at least 2 sub-detectors.")

    return validated.model_dump() if hasattr(validated, "model_dump") else value


def _admit_llm_alert_write(
    context: dict[str, Any],
    *,
    detector_config: dict[str, Any] | None,
    enabled: bool,
    calculation_interval: Any,
    instance: AlertConfiguration | None,
) -> None:
    """Run the AI detector's write rules and translate a refusal into this endpoint's 400.

    Call inside the transaction that saves, holding the row lock for an update: the
    admission takes the team's cap lock when the write adds an enabled AI alert.
    """
    try:
        refusal = admit_llm_alert_write(
            LLMAlertWrite(
                team_id=context["team_id"],
                organization=context["get_organization"](),
                # An existing alert keeps its creator, and that is who its checks run as.
                principal=instance.created_by if instance is not None else context["request"].user,
                detector_config=detector_config,
                enabled=enabled,
                calculation_interval=calculation_interval,
                existing=instance,
            )
        )
    except LLMDetectorUnavailableError as unavailable_error:
        raise LLMDetectorUnavailable(str(unavailable_error)) from unavailable_error
    if refusal is None:
        return
    if refusal.field:
        raise ValidationError({refusal.field: [refusal.message]})
    raise ValidationError(refusal.message)


def _enforce_alert_feature_flags(context: dict[str, Any], insight: Insight) -> None:
    # Shared by create/update (AlertSerializer) and simulate (AlertSimulateSerializer), so a
    # non-alertable insight kind gets the same rejection on every alerts entry point.
    kind = insight.alertable_query_kind
    if kind is None:
        raise ValidationError("Alerts are not supported for this insight.")


def _token_lacks_metrics_scope(request) -> bool:
    return key_scopes_lack_metrics(get_authenticator_scopes(request.successful_authenticator))


def _require_write_scope_for_charged_simulation(request, detector_config: Any) -> None:
    """An AI or forecast simulation makes real model calls, so a read-only token must not start one.

    Every other mode of this endpoint only reads: a statistical simulation is a ClickHouse
    query. These spend the organization's model budget, which is a side effect a token
    scoped to read alerts and insights was never granted.
    """
    if isinstance(detector_config, str):
        try:
            detector_config = json.loads(detector_config)
        except ValueError:
            return
    if not calls_ai_gateway(detector_config):
        return
    key_scopes = get_authenticator_scopes(request.successful_authenticator)
    # Session auth carries no scopes; it is gated by team membership and access control.
    if key_scopes is None or "*" in key_scopes or "alert:write" in key_scopes:
        return
    raise InsufficientScope(
        ["alert:write"],
        detail="Simulating the AI or forecast detector makes a model call, so it needs the 'alert:write' scope. "
        "A statistical detector simulates with 'alert:read'.",
    )


def _require_metrics_scope_for_programmatic_auth(context: dict[str, Any], insight: Insight) -> None:
    # An alert on a metrics insight executes the query as `created_by` and delivers the computed
    # value and labels in notifications, so a programmatic token must also carry the metrics data
    # scope — otherwise `alert:write` alone becomes a metrics-read oracle bypassing the explicit
    # product-scope gate on the query endpoints.
    if insight.alertable_query_kind != NodeKind.METRICS_QUERY:
        return
    if _token_lacks_metrics_scope(context["request"]):
        raise InsufficientScope(["metrics:read"])


class AlertConfigUnion(RootModel):
    """Per-insight-kind alert config, discriminated by ``type`` — keeps the OpenAPI (and the
    generated frontend types and MCP tool schemas) in sync with every kind alerts support."""

    root: Annotated[
        TrendsAlertConfig | HogQLAlertConfig | FunnelsAlertConfig | MetricsAlertConfig,
        PydanticField(discriminator="type"),
    ]


@extend_schema_field(AlertConfigUnion)  # type: ignore[arg-type]
class AlertConfigField(serializers.JSONField):
    pass


@extend_schema_field(DetectorConfig)  # type: ignore[arg-type]
class DetectorConfigField(serializers.JSONField):
    pass


@extend_schema_field(
    {
        "oneOf": [{"type": "integer"}, {"type": "string"}],
        "description": "Numeric insight ID or saved insight short ID.",
    }
)
class TeamScopedInsightReferenceField(TeamScopedPrimaryKeyRelatedField):
    """Resolve an insight by its database ID or its user-facing short ID."""

    def to_internal_value(self, data: object) -> Insight:
        if isinstance(data, bool) or not isinstance(data, (str, int)):
            self.fail("incorrect_type", data_type=type(data).__name__)

        insight = resolve_insight_by_id_or_short_id(self.get_queryset(), data)
        if insight is not None:
            return insight

        self.fail("does_not_exist", pk_value=data)


class ThresholdSerializer(serializers.ModelSerializer):
    configuration = ThresholdConfigurationField(
        help_text="Threshold bounds and type. Includes bounds (lower/upper floats) and type (absolute or percentage). "
        "For threshold-based alerts (no detector_config), at least one of lower or upper must be set.",
    )
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Optional name for the threshold.",
    )

    class Meta:
        model = Threshold
        fields = [
            "id",
            "created_at",
            "name",
            "configuration",
        ]
        read_only_fields = [
            "id",
            "created_at",
        ]

    def validate(self, data):
        instance = Threshold(**data)
        instance.clean()
        return data


def _destination_deliveries(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Only Slack names its own channel; the rest repeat a bare type name, so carry the hog
    # function id to tell two apart — never the webhook URL, which is the credential.
    labelled = []
    for row in rows:
        label = row.get("target") or "Destination"
        target_id = row.get("target_id")
        if target_id and row.get("template") != DestinationType.SLACK.value:
            label = f"{label} · {target_id[-4:]}"
        labelled.append({**row, "display_label": label})
    return labelled


class AlertDeliverySerializer(serializers.Serializer):
    channel = serializers.CharField(help_text="Delivery channel: 'email' or 'hog_function' (destinations).")
    target = serializers.CharField(help_text="Email address, or destination name, that received the notification.")
    target_id = serializers.CharField(
        required=False, allow_null=True, help_text="Hog function ID, for destination deliveries. Null for email."
    )
    template = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Destination template: 'slack', 'discord', 'webhook', or 'teams'. Null for email.",
    )
    status = serializers.CharField(help_text="Delivery status. Always 'accepted', for a confirmed send.")
    at = serializers.DateTimeField(allow_null=True, help_text="When the delivery was recorded.")
    display_label = serializers.CharField(
        help_text="Ready-to-display description of the delivery, e.g. 'Email: a@example.com' or 'Slack #eng-alerts'."
    )


class AlertCheckSerializer(serializers.ModelSerializer):
    targets_notified = serializers.SerializerMethodField()
    error = serializers.SerializerMethodField(allow_null=True)
    investigation_notebook_short_id = serializers.SerializerMethodField(
        help_text="Short ID of the Notebook produced by the investigation agent, when the agent ran for this check."
    )
    deliveries = serializers.SerializerMethodField(
        allow_null=True,
        help_text="Destinations that accepted this check's notification, one record per destination "
        "(channel, target, status, at). Null when no delivery receipt was recorded, which covers "
        "checks that notified nobody and checks predating delivery receipts.",
    )

    class Meta:
        model = AlertCheck
        fields = [
            "id",
            "created_at",
            "calculated_value",
            "state",
            "error",
            "targets_notified",
            "anomaly_scores",
            "triggered_points",
            "triggered_dates",
            "interval",
            "triggered_metadata",
            "investigation_status",
            "investigation_verdict",
            "investigation_summary",
            "investigation_notebook_short_id",
            "notification_sent_at",
            "notification_suppressed_by_agent",
            "deliveries",
        ]
        read_only_fields = fields

    def get_targets_notified(self, instance: AlertCheck) -> bool:
        return instance.targets_notified != {}

    def get_error(self, instance: AlertCheck) -> dict[str, str] | None:
        if not isinstance(instance.error, dict):
            return None
        message = instance.error.get("message")
        if not isinstance(message, str):
            return None
        # Only reasons written for the alert's owner pass through. Anything else may carry an
        # internal detail, so the history shows a generic message instead.
        code = instance.error.get("code")
        if code in ("email_unavailable", "invalid_configuration") or code in (
            DETECTOR_UNAVAILABLE_ERROR_CODES | DETECTOR_PAUSED_ERROR_CODES
        ):
            return {"code": code, "message": message}
        return {"message": "This alert encountered an error. Check the alert configuration and try again."}

    def get_investigation_notebook_short_id(self, instance: AlertCheck) -> str | None:
        notebook = instance.investigation_notebook
        return notebook.short_id if notebook is not None else None

    @extend_schema_field(AlertDeliverySerializer(many=True))
    def get_deliveries(self, instance: AlertCheck) -> list[dict[str, Any]] | None:
        if not instance.has_delivery_receipts:
            return None
        notified = instance.targets_notified or {}
        accepted_at = instance.notification_sent_at.isoformat() if instance.notification_sent_at else None
        emails = [
            {
                "channel": "email",
                "target": email,
                "status": "accepted",
                "at": accepted_at,
                "display_label": f"Email: {email}",
            }
            for email in notified.get("users") or []
        ]
        return emails + _destination_deliveries(notified.get("destinations") or [])


class AlertSubscriptionSerializer(serializers.ModelSerializer):
    # nosemgrep: unscoped-primary-key-related-field — User model is not team-scoped; validate() checks team membership
    user = serializers.PrimaryKeyRelatedField(queryset=User.objects.filter(is_active=True), required=True)

    class Meta:
        model = AlertSubscription
        fields = ["id", "user", "alert_configuration"]
        read_only_fields = ["id", "alert_configuration"]

    def validate(self, data):
        user: User = data["user"]
        alert_configuration = data["alert_configuration"]

        if not user.teams.filter(pk=alert_configuration.team_id).exists():
            raise serializers.ValidationError("User does not belong to the same organization as the alert's team.")

        return data


@extend_schema_field(
    {
        "type": "string",
        "nullable": True,
        "description": "Snooze the alert until this time. Pass a relative date string (e.g. '2h', '1d') or null to unsnooze.",
    }
)
class RelativeDateTimeField(serializers.DateTimeField):
    def to_internal_value(self, data):
        return data


class AlertSerializer(SearchMatchTypeSerializerMixin, serializers.ModelSerializer):
    managed_via = serializers.SerializerMethodField(help_text=MANAGED_VIA_HELP)
    evaluation_delay_intervals = serializers.IntegerField(
        min_value=0,
        max_value=100,
        required=False,
        help_text="Skip this many completed insight intervals after excluding the ongoing interval (0-100, default 0). "
        "Time-series Trends only. A positive delay requires check_ongoing_interval=false. Uses the insight interval, "
        "not the check frequency. Allows late data to arrive, but also delays detection of real problems.",
    )
    fires_per_breakdown_value = serializers.BooleanField(
        required=False,
        help_text="Whether each breakdown value fires and resolves on its own, with its own notification. "
        "When false (the default), the alert fires once when any value breaches. Threshold alerts on trends "
        "insights with a breakdown only. Changing it ends the alert's open firings.",
    )
    created_by = UserBasicSerializer(read_only=True)
    checks = AlertCheckSerializer(
        many=True,
        read_only=True,
        help_text="Alert check results. By default returns the last 5. Use checks_date_from and checks_date_to (e.g. '-24h', '-7d') to get checks within a time window, checks_limit to cap how many are returned (default 5, max 500), and checks_offset to skip the newest N checks for pagination (0-based). Newest checks first. Only populated on retrieve.",
    )
    checks_total = serializers.SerializerMethodField(
        read_only=True,
        help_text="Total alert checks matching the retrieve filters (date window). Only set on alert retrieve; omitted otherwise.",
    )
    threshold = ThresholdSerializer(
        help_text="Threshold configuration with bounds and type for evaluating the alert.",
    )
    condition = AlertConditionField(
        required=False,
        allow_null=True,
        help_text="Alert condition type. Determines how the value is evaluated: absolute_value, relative_increase, or relative_decrease.",
    )
    config = AlertConfigField(
        required=False,
        allow_null=True,
        help_text=(
            "Per-insight-kind alert configuration, discriminated by `type`. TrendsAlertConfig: series_index "
            "(which series to monitor) and check_ongoing_interval (whether to check the current incomplete "
            "interval). HogQLAlertConfig (SQL insights): column (which result column to evaluate, defaults to "
            "the single numeric column), evaluation ('last_row' checks the latest value of an oldest->newest query, "
            "'first_row' checks the first value of a newest->oldest query, 'any_row' fires if any row breaches), and "
            "label_column (names the evaluated row(s) in breach messages, in every evaluation mode). "
            "FunnelsAlertConfig (funnel insights): funnel_step (the step to monitor, null for the overall "
            "last step), metric ('conversion_from_start' or 'conversion_from_previous'), and "
            "check_ongoing_interval (historical-trend funnels: also evaluate the current in-progress period). "
            "Steps funnels support only absolute_value conditions; historical-trend funnels also support "
            "relative_increase/relative_decrease (compared against the prior period)."
        ),
    )
    detector_config = DetectorConfigField(required=False, allow_null=True)
    insight = TeamScopedPrimaryKeyRelatedField(
        queryset=Insight.objects.all(),
        help_text="Insight ID monitored by this alert. Note: Response returns full InsightBasicSerializer object.",
    )
    pagerduty_available = serializers.BooleanField(
        source="platform_owned",
        read_only=True,
        help_text="Whether this alert can open PagerDuty incidents. Add one with destinations/pagerduty.",
    )
    destination_count = serializers.SerializerMethodField(
        help_text=(
            "How many active notification destinations the alert sends to, such as Slack channels and webhooks, "
            "each counted once. Subscribed users are not included."
        )
    )
    insight_short_id = serializers.CharField(
        source="insight.short_id",
        read_only=True,
        help_text="Short ID of the insight monitored by this alert.",
    )
    insight_display_name = serializers.SerializerMethodField(
        read_only=True,
        help_text="Display name of the insight monitored by this alert.",
    )
    llm_detector_available = serializers.SerializerMethodField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Whether this alert can use the AI detector, judged for the person who created it, since scheduled "
            "checks run as the creator. Only computed when retrieving a single alert; null elsewhere."
        ),
    )
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Human-readable name for the alert.",
    )
    # nosemgrep: unscoped-primary-key-related-field — User model is not team-scoped; validate_subscribed_users() checks team membership
    subscribed_users = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(is_active=True),
        many=True,
        required=True,
        allow_empty=True,
        help_text="User IDs to subscribe to this alert. Note: Response returns full UserBasicSerializer object.",
    )
    enabled = serializers.BooleanField(
        required=False,
        help_text="Whether the alert is actively being evaluated.",
    )
    calculation_interval = serializers.ChoiceField(
        choices=AlertConfiguration.CALCULATION_INTERVAL_CHOICES,
        required=False,
        help_text="How often the alert is checked: real time (Scale+), every 15 minutes (Boost+), hourly, daily, weekly, or monthly.",
    )
    schedule_start_time = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Local time that starts alert checks in HH:MM format. Updating this value recalculates the next check. Set null to remove the custom start time.",
    )
    snoozed_until = RelativeDateTimeField(
        allow_null=True,
        required=False,
        help_text="Snooze the alert until this time. Pass a relative date string (e.g. '2h', '1d') or null to unsnooze.",
    )
    skip_weekend = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Skip alert evaluation on weekends (Saturday and Sunday, local to project timezone).",
    )
    schedule_restriction = ScheduleRestrictionField(
        required=False,
        allow_null=True,
        help_text="Blocked local time windows (HH:MM in the project timezone). Interval is half-open [start, end): "
        "start inclusive, end exclusive. Use blocked_windows array of {start, end}. Null disables.",
    )
    investigation_agent_enabled = serializers.BooleanField(
        required=False,
        help_text="When enabled, an investigation agent runs on each check where the alert fires, up to three times per firing episode, and writes findings to a Notebook linked from the alert check. An episode is the run of consecutive firing checks since the last check that did not fire. A later investigation of the same episode that reaches a different verdict sends one follow-up notification, unless investigation_inconclusive_action suppresses it. Only effective for detector-based (anomaly) alerts.",
    )
    investigation_gates_notifications = serializers.BooleanField(
        required=False,
        help_text="When enabled (and investigation_agent_enabled is on), the first fire of an episode is held until the investigation agent produces a verdict, and that notification is suppressed when the verdict is false_positive (and optionally when inconclusive). Later fires of the same episode notify without waiting. A safety-net task force-fires after a few minutes if the investigation stalls.",
    )
    investigation_inconclusive_action = serializers.ChoiceField(
        choices=[("notify", "Notify"), ("suppress", "Suppress")],
        required=False,
        help_text="How to handle an 'inconclusive' verdict: whether gated notifications fire and whether the investigation surfaces in the Signals inbox. 'notify' is the safe default — an agent that can't be sure is itself useful signal. False positives never reach the inbox regardless of this setting.",
    )
    state = serializers.CharField(
        read_only=True,
        help_text="Current alert state: Firing, Not firing, Errored, or Snoozed.",
    )
    last_value = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="The last calculated value from the most recent alert check.",
    )

    def get_checks_total(self, obj: AlertConfiguration) -> int | None:
        return getattr(obj, "checks_total", None)

    def get_insight_display_name(self, obj: AlertConfiguration) -> str:
        return obj.insight.name or obj.insight.derived_name or "Untitled insight"

    @extend_schema_field(serializers.IntegerField())
    def get_destination_count(self, obj: AlertConfiguration) -> int:
        shown = getattr(obj, "destination_count", None)
        if shown is None:
            _show_destination_counts([obj])
            shown = obj.destination_count  # type: ignore[attr-defined]
        return shown

    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def get_llm_detector_available(self, obj: AlertConfiguration) -> bool | None:
        # One flag evaluation per alert is fine on the alert detail view, and nowhere else: not on
        # a list, and not when the alert is nested inside another resource such as a dashboard.
        if self.root is not self or getattr(self.context.get("view"), "action", None) != "retrieve":
            return None
        if obj.created_by is None:
            return False
        try:
            return (
                llm_detector_access_error(
                    distinct_id=str(obj.created_by.distinct_id), organization=self.context["get_organization"]()
                )
                is None
            )
        except LLMDetectorUnavailableError:
            return None

    class Meta:
        model = AlertConfiguration
        fields = [
            "id",
            "created_by",
            "created_at",
            "insight",
            "insight_short_id",
            "insight_display_name",
            "llm_detector_available",
            "pagerduty_available",
            "destination_count",
            "name",
            "subscribed_users",
            "threshold",
            "condition",
            "state",
            "enabled",
            "last_notified_at",
            "last_checked_at",
            "schedule_start_time",
            "next_check_at",
            "checks",
            "checks_total",
            "config",
            "detector_config",
            "evaluation_delay_intervals",
            "calculation_interval",
            "snoozed_until",
            "skip_weekend",
            "schedule_restriction",
            "last_value",
            "investigation_agent_enabled",
            "investigation_gates_notifications",
            "investigation_inconclusive_action",
            "fires_per_breakdown_value",
            "search_match_type",
            "managed_via",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "state",
            "last_notified_at",
            "last_checked_at",
            "next_check_at",
            "pagerduty_available",
        ]

    @extend_schema_field(serializers.DictField(child=serializers.DateTimeField()))
    def get_managed_via(self, instance: AlertConfiguration) -> dict[str, str]:
        # `_show_platform_status` sets it on an alert the platform owns.
        stamps: dict[str, datetime] = getattr(instance, "managed_via", {})
        return {client: self.fields["created_at"].to_representation(at) for client, at in stamps.items()}

    def to_representation(self, instance: AlertConfiguration) -> dict[str, Any]:
        # Deferred: the insight API serializer drags the product-analytics query-runner chain;
        # keeping it out of module scope lets this module connect its delete receivers at
        # AppConfig.ready() without pulling that chain onto startup.
        from products.product_analytics.backend.presentation.insight import InsightBasicSerializer  # noqa: PLC0415

        data = super().to_representation(instance)
        shown = getattr(instance, "platform_subscribers", None)
        subscribers = shown if shown is not None else instance.subscribed_users.all()
        data["subscribed_users"] = UserBasicSerializer(subscribers, many=True, read_only=True).data
        data["insight"] = InsightBasicSerializer(instance.insight).data
        data["fires_per_breakdown_value"] = bool(instance.fires_per_breakdown_value)
        if data.get("checks_total") is None:
            data.pop("checks_total", None)
        return data

    def _new_threshold(self, threshold_data, validated_data) -> Threshold:
        return Threshold(
            **threshold_data,
            team_id=self.context["team_id"],
            created_by=self.context["request"].user,
            insight_id=validated_data["insight"].id,
        )

    def add_threshold(self, threshold_data, validated_data):
        threshold_instance = self._new_threshold(threshold_data, validated_data)
        threshold_instance.save()
        return threshold_instance

    @transaction.atomic
    def create(self, validated_data: dict) -> AlertConfiguration:
        validated_data["team_id"] = self.context["team_id"]
        validated_data["created_by"] = self.context["request"].user
        team = self.context["get_team"]()
        # Before the locks below, so the flag read never runs while they are held.
        native = creates_native_alert(team.id)
        if DetectorType.LLM.value in _detector_types(validated_data.get("detector_config")):
            insight = validated_data["insight"]
            if not lock_insight_for_evaluation(team_id=team.id, insight_id=insight.id):
                raise ValidationError({"insight": ["The insight no longer exists. Refresh the alert."]})
            insight.refresh_from_db()
            _reject_deleted_insight(insight)
            validated_data = self.validate(validated_data)
        current_count = AlertConfiguration.team_alert_count(team.id)
        check_count_limit(
            team=team,
            key=LimitKey.MAX_ALERTS_PER_TEAM,
            current_count=current_count,
            user=self.context["request"].user,
        )
        subscribed_users = validated_data.pop("subscribed_users")
        threshold_data = validated_data.pop("threshold", None)

        with transaction.atomic():
            _admit_llm_alert_write(
                self.context,
                detector_config=validated_data.get("detector_config"),
                enabled=validated_data.get("enabled", True) is True,
                calculation_interval=validated_data.get("calculation_interval", AlertCalculationInterval.DAILY),
                instance=None,
            )
            # Again under the lock, because `validate` checked before this transaction began. After the
            # insight lock and the AI detector's admission, so the lock order matches `update`'s and
            # the admission's flag reads never run while this team-wide lock is held.
            if refusal := AlertConfiguration.create_limit_error(
                team_id=team.id,
                organization=team.organization,
                calculation_interval=validated_data.get("calculation_interval", AlertCalculationInterval.DAILY),
                enabled=validated_data.get("enabled", True) is True,
            ):
                raise ValidationError({refusal.field: [refusal.message]})
            if native:
                return self._create_native(validated_data, subscribed_users, threshold_data)
            new_threshold = (
                NewAlertThreshold(
                    configuration=threshold_data.get("configuration"),
                    name=threshold_data.get("name", ""),
                    created_by_id=self.context["request"].user.id,
                )
                if threshold_data
                else None
            )

            per_breakdown_value = validated_data.pop("fires_per_breakdown_value", False)
            instance: AlertConfiguration = super().create(validated_data)
            if instance.schedule_start_time is not None:
                instance.next_check_at = next_check_at_after_schedule_restriction_change(instance)
                instance.save(update_fields=["next_check_at"])
            if hand_over_new_alert(
                team_id=instance.team_id,
                alert_id=instance.id,
                at=timezone.now(),
                threshold=new_threshold,
                fires_per_breakdown_value=per_breakdown_value,
            ):
                instance.refresh_from_db(fields=["owner", "owner_changed_at"])
                if threshold_data:
                    threshold = self._new_threshold(threshold_data, validated_data)
                    threshold.id = instance.id
                    threshold.created_at = instance.created_at
                    instance.threshold = threshold
                instance.fires_per_breakdown_value = per_breakdown_value
            elif per_breakdown_value:
                raise ValidationError({"fires_per_breakdown_value": [_PER_VALUE_NEEDS_PLATFORM]})
            elif threshold_data:
                instance.refresh_from_db(fields=["threshold"])

        if instance.platform_owned:
            # The hand-over above copied the alert before it had subscribers.
            set_moved_alert_subscribers(
                team_id=instance.team_id,
                alert_id=instance.id,
                user_ids=[user.id for user in subscribed_users],
                actor_id=self.context["request"].user.id,
                was_impersonated=is_impersonated(self.context["request"]),
            )
            _show_platform_subscribers([instance])
        else:
            for user in subscribed_users:
                AlertSubscription.objects.create(
                    user=user, alert_configuration=instance, created_by=self.context["request"].user
                )
            sync_alert_subscriber_destinations(team_id=instance.team_id, alert_id=instance.id)

        instance.report_created(
            self.context["request"].user,
            analytics_props=get_request_analytics_properties(self.context["request"]),
        )
        return instance

    def _create_native(
        self, validated_data: dict, subscribed_users: list[User], threshold_data: dict | None
    ) -> AlertConfiguration:
        """`create` for a team whose new alerts get no insight row, after the same checks. The platform
        keeps the alert and its subscribers, and the response carries the platform's id."""
        fields = dict(validated_data)
        _, fields["snoozed_until"] = _popped_snooze(fields)
        team_id = fields.pop("team_id")
        insight = fields.pop("insight")
        created_by = fields.pop("created_by")
        if threshold_data:
            fields["threshold"] = threshold_data.get("configuration")
            fields["threshold_name"] = threshold_data.get("name", "")
        with _platform_write_errors():
            view = create_native_alert(
                team_id=team_id, insight_id=insight.id, created_by_id=created_by.id, fields=fields
            )
        set_native_subscribers(
            team_id=team_id,
            alert_id=view.id,
            user_ids=[user.id for user in subscribed_users],
            actor_id=self.context["request"].user.id,
            was_impersonated=is_impersonated(self.context["request"]),
        )
        created = AlertConfiguration.from_platform_view(view, team_id=team_id)
        assert created is not None
        _show_platform_status([created], now=timezone.now())
        _show_platform_subscribers([created])
        created.report_created(
            self.context["request"].user,
            analytics_props=get_request_analytics_properties(self.context["request"]),
        )
        return created

    @transaction.atomic
    def update(self, instance, validated_data):
        if instance.has_no_insight_row:
            return self._update_native(instance, validated_data)
        current_insight_id = AlertConfiguration.objects.get(pk=instance.pk).insight_id
        target_insight = validated_data.get("insight")
        insight_ids = {current_insight_id, target_insight.id if target_insight else current_insight_id}
        # Use the evaluation lock order so query edits cannot pass validation during this save.
        for insight_id in sorted(insight_ids):
            if not lock_insight_for_evaluation(team_id=instance.team_id, insight_id=insight_id):
                raise ValidationError({"insight": ["The insight no longer exists. Refresh the alert."]})
        instance = AlertConfiguration.objects.select_for_update(no_key=True).get(pk=instance.pk)
        if instance.insight_id != current_insight_id:
            raise ValidationError({"insight": ["The alert's insight changed. Retry the update."]})
        if target_insight:
            target_insight.refresh_from_db()
            _reject_deleted_insight(target_insight)
        if instance.platform_owned:
            return self._update_moved(instance, validated_data)
        # Recheck the combined configuration after concurrent updates have finished.
        self.instance = instance
        validated_data = self.validate(validated_data)
        enabled_changed = "enabled" in validated_data and validated_data["enabled"] != instance.enabled
        resulting_enabled = validated_data.get("enabled", instance.enabled) is True
        previous = self._admitted(instance, validated_data, resulting_enabled=resulting_enabled)
        enable_now = enabled_changed and validated_data["enabled"]
        if enable_now:
            apply_enable(instance)

        snoozed_until_param, snoozed_until = _popped_snooze(validated_data)
        snooze_changed = snoozed_until_param is not serializers.empty

        conditions_or_threshold_changed = False

        threshold_data = validated_data.pop("threshold", None)
        if threshold_data is not None:
            if threshold_data == {}:
                instance.threshold = None
                conditions_or_threshold_changed = True
            elif instance.threshold:
                previous_threshold_configuration = instance.threshold.configuration
                threshold_instance = instance.threshold
                for key, value in threshold_data.items():
                    setattr(threshold_instance, key, value)
                threshold_instance.save()
                if previous_threshold_configuration != threshold_instance.configuration:
                    conditions_or_threshold_changed = True
            else:
                threshold_instance = self.add_threshold(threshold_data, validated_data)
                validated_data["threshold"] = threshold_instance
                conditions_or_threshold_changed = True

        subscribed_users = validated_data.pop("subscribed_users", None)
        if subscribed_users is not None:
            AlertSubscription.objects.filter(alert_configuration=instance).exclude(user__in=subscribed_users).delete()
            for user in subscribed_users:
                # nosemgrep: idor-lookup-without-team (user team membership validated by viewset)
                AlertSubscription.objects.get_or_create(
                    user=user, alert_configuration=instance, defaults={"created_by": self.context["request"].user}
                )

        evaluation_changed = conditions_or_threshold_changed or any(
            validated_data.get(field, getattr(instance, field)) != getattr(instance, field)
            for field in ("condition", "config", "skip_weekend", "detector_config", "evaluation_delay_intervals")
        )
        calculation_interval_changed = (
            "calculation_interval" in validated_data
            and validated_data["calculation_interval"] != instance.calculation_interval
        )
        rescheduled = enable_now or evaluation_changed or calculation_interval_changed
        if rescheduled:
            if evaluation_changed:
                apply_threshold_change(instance)
            # Keep the due timestamp so the scheduler metric can measure a
            # recheck that remains unhandled. Null is reserved for a brand-new
            # alert that has never had a scheduling timestamp.
            instance.next_check_at = timezone.now()

        if snooze_changed:
            instance.snoozed_until = snoozed_until
            if snoozed_until_param is None:
                apply_unsnooze(instance)
            else:
                apply_snooze(instance)

        if not resulting_enabled:
            apply_disable(instance)

        if snooze_changed:
            AlertCheck.objects.create(
                alert_configuration=instance,
                calculated_value=None,
                condition=instance.condition,
                targets_notified={},
                state=instance.state,
                error=None,
            )

        schedule_restriction_changed = False
        schedule_start_time_changed = False
        if "schedule_restriction" in validated_data:
            new_sr = validated_data["schedule_restriction"]
            if new_sr != instance.schedule_restriction:
                schedule_restriction_changed = True
        if "schedule_start_time" in validated_data:
            schedule_start_time_changed = validated_data["schedule_start_time"] != instance.schedule_start_time

        instance = super().update(instance, validated_data)
        rescheduled = rescheduled or schedule_restriction_changed or schedule_start_time_changed
        if schedule_restriction_changed or schedule_start_time_changed:
            instance.next_check_at = next_check_at_after_schedule_restriction_change(instance)
            instance.save(update_fields=["next_check_at"])
        # The insight decides the in-app destination's resource, so any edit can change the copy's subscribers.
        sync_alert_subscriber_destinations(team_id=instance.team_id, alert_id=instance.id)
        # Again under the lock, because `validate` counted without it and another update can race.
        self._recheck_real_time_limit(instance, previous)

        instance.report_updated(
            self.context["request"].user,
            analytics_props=get_request_analytics_properties(self.context["request"]),
        )
        return instance

    def _update_moved(self, instance: AlertConfiguration, validated_data: dict) -> AlertConfiguration:
        """`update` for an alert the platform owns that keeps an insight row, which the caller locked.
        The alert's settings and subscribers live on its copy, so the edit starts from the copy and writes
        only the copy. The row keeps the insight, which the API checks access against."""
        lock_source_configuration(team_id=instance.team_id, public_id=instance.id)
        if instance.id not in _show_copy_settings([instance]):
            raise Http404
        locked_insight_id = instance.insight_id
        subscribed_users = validated_data.pop("subscribed_users", None)
        edit = self._start_platform_edit(instance, validated_data)

        threshold_data = edit.validated_data.pop("threshold", None)
        threshold_before = instance.threshold.configuration if instance.threshold else None
        if threshold_data == {}:
            instance.threshold = None
        elif threshold_data is not None:
            threshold = copy.copy(instance.threshold) if instance.threshold else None
            if threshold is None:
                threshold = Threshold(id=instance.id, team_id=instance.team_id, created_at=instance.created_at)
            threshold.configuration = threshold_data.get("configuration")
            threshold.name = threshold_data.get("name", threshold.name)
            instance.threshold = threshold
        rescheduled = _apply_platform_edit(
            instance, edit.validated_data, threshold_before=threshold_before, enable_now=edit.enable_now
        )
        with _platform_write_errors():
            write_moved_alert_edit(
                team_id=instance.team_id,
                alert_id=instance.id,
                changes=_platform_changes(instance, edit.validated_data, threshold_changed=threshold_data is not None),
                snooze_changed=edit.snooze_changed,
                rescheduled=rescheduled,
            )

        # The insight names the in-app destination's resource, so moving the alert rewrites its subscribers too.
        if subscribed_users is not None or instance.insight_id != locked_insight_id:
            set_moved_alert_subscribers(
                team_id=instance.team_id,
                alert_id=instance.id,
                user_ids=[user.id for user in subscribed_users] if subscribed_users is not None else None,
                actor_id=self.context["request"].user.id,
                was_impersonated=is_impersonated(self.context["request"]),
            )
        # Again under the lock, because `validate` counted without it and another update can race. After
        # the copy's write, because the platform locks a copy before this lock.
        self._recheck_real_time_limit(instance, edit.previous)

        instance.report_updated(
            self.context["request"].user,
            analytics_props=get_request_analytics_properties(self.context["request"]),
        )
        return instance

    def _update_native(self, instance: AlertConfiguration, validated_data: dict) -> AlertConfiguration:
        """`update` for an alert with no insight row. It runs the same checks, then writes the edit to
        the platform, which keeps the alert and its subscribers."""
        target_insight = validated_data.get("insight")
        insight_ids = {instance.insight_id, target_insight.id if target_insight else instance.insight_id}
        # The lock order of `update`: insights, then the alert, which the platform locks as its copy.
        for insight_id in sorted(insight_ids):
            if not lock_insight_for_evaluation(team_id=instance.team_id, insight_id=insight_id):
                raise ValidationError({"insight": ["The insight no longer exists. Refresh the alert."]})
        view = rowless_insight_alert_view(instance.team_id, instance.id, lock=True)
        locked = AlertConfiguration.from_platform_view(view, team_id=instance.team_id) if view is not None else None
        if locked is None:
            raise Http404
        if locked.insight_id != instance.insight_id:
            raise ValidationError({"insight": ["The alert's insight changed. Retry the update."]})
        instance = locked
        locked_insight_id = locked.insight_id
        if target_insight:
            target_insight.refresh_from_db()
            _reject_deleted_insight(target_insight)
        subscribed_users = validated_data.pop("subscribed_users", None)
        edit = self._start_platform_edit(instance, validated_data)
        validated_data = edit.validated_data
        snooze_changed = edit.snooze_changed

        threshold_data = validated_data.pop("threshold", None)
        threshold_before = instance.threshold.configuration if instance.threshold else None
        if threshold_data == {}:
            instance.threshold = None
        elif threshold_data is not None:
            instance.threshold = Threshold(
                team_id=instance.team_id,
                insight=instance.insight,
                name=threshold_data.get("name", instance.threshold.name if instance.threshold else ""),
                configuration=threshold_data.get("configuration"),
            )
        rescheduled = _apply_platform_edit(
            instance, validated_data, threshold_before=threshold_before, enable_now=edit.enable_now
        )
        with _platform_write_errors():
            view = write_native_alert_edit(
                team_id=instance.team_id,
                alert_id=instance.id,
                changes=_platform_changes(instance, validated_data, threshold_changed=threshold_data is not None),
                snooze_changed=snooze_changed,
                rescheduled=rescheduled,
            )
        # After the platform locked its copy, as in `update`.
        self._recheck_real_time_limit(instance, edit.previous)
        updated = AlertConfiguration.from_platform_view(view, team_id=instance.team_id) if view is not None else None
        if updated is None:
            raise Http404
        # The insight names the in-app destination's resource, so moving the alert rewrites its subscribers too.
        if subscribed_users is not None or updated.insight_id != locked_insight_id:
            set_native_subscribers(
                team_id=updated.team_id,
                alert_id=updated.id,
                user_ids=[user.id for user in subscribed_users]
                if subscribed_users is not None
                else platform_subscriber_ids(team_id=updated.team_id, alert_ids=[updated.id]).get(updated.id, ()),
                actor_id=self.context["request"].user.id,
                was_impersonated=is_impersonated(self.context["request"]),
            )
        updated.report_updated(
            self.context["request"].user,
            analytics_props=get_request_analytics_properties(self.context["request"]),
        )
        return updated

    def _start_platform_edit(self, instance: AlertConfiguration, validated_data: dict) -> "_PlatformEdit":
        """Validates and admits an edit the platform writes, and puts its snooze on `instance`."""
        self.instance = instance
        validated_data = self.validate(validated_data)
        resulting_enabled = validated_data.get("enabled", instance.enabled) is True
        previous = self._admitted(instance, validated_data, resulting_enabled=resulting_enabled)
        snoozed_until_param, snoozed_until = _popped_snooze(validated_data)
        snooze_changed = snoozed_until_param is not serializers.empty
        if snooze_changed:
            instance.snoozed_until = snoozed_until
        return _PlatformEdit(
            validated_data=validated_data,
            previous=previous,
            enable_now=resulting_enabled and not instance.enabled,
            snooze_changed=snooze_changed,
        )

    def _admitted(
        self, instance: AlertConfiguration, validated_data: dict, *, resulting_enabled: bool
    ) -> AlertConfiguration:
        """Runs the AI detector's admission, and returns the state before this update, which decides
        whether the update adds an active real-time alert."""
        _admit_llm_alert_write(
            self.context,
            detector_config=validated_data.get("detector_config", instance.detector_config),
            enabled=resulting_enabled,
            calculation_interval=validated_data.get("calculation_interval", instance.calculation_interval),
            instance=instance,
        )
        return AlertConfiguration(
            id=instance.id, calculation_interval=instance.calculation_interval, enabled=instance.enabled
        )

    def _recheck_real_time_limit(self, instance: AlertConfiguration, previous: AlertConfiguration) -> None:
        if msg := AlertConfiguration.update_limit_error(
            team_id=instance.team_id,
            organization=self.context["get_organization"](),
            calculation_interval=instance.calculation_interval,
            enabled=instance.enabled,
            existing=previous,
        ):
            raise ValidationError({"calculation_interval": [msg]})

    def validate_schedule_start_time(self, value: str | None) -> str | None:
        try:
            return validate_and_normalize_schedule_start_time(value)
        except ValueError:
            raise serializers.ValidationError("Invalid schedule start time.")

    def validate_detector_config(self, value):
        if value is None:
            return value
        return _validate_detector_config(value)

    def validate_snoozed_until(self, value):
        if value is not None and not isinstance(value, str):
            raise ValidationError("snoozed_until has to be passed in string format")

        return value

    def validate_insight(self, value):
        if not value:
            return value
        _require_insight_viewer_access(self.context, value)
        _enforce_alert_feature_flags(self.context, value)
        return value

    def validate_subscribed_users(self, value):
        for user in value:
            if not user.teams.filter(pk=self.context["team_id"]).exists():
                raise ValidationError("User does not belong to the same organization as the alert's team.")
        return value

    def validate_schedule_restriction(self, value):
        try:
            return validate_and_normalize_schedule_restriction(value)
        except ValueError:
            raise serializers.ValidationError("Invalid schedule restriction.")

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        team = self.context["get_team"]()
        actor = self.context["request"].user
        insight = attrs.get("insight") or (self.instance.insight if self.instance else None)
        if insight is None:
            raise ValidationError({"insight": ["Insight is required."]})
        if insight.team_id != team.id:
            raise ValidationError({"insight": ["This insight does not belong to your team."]})
        _require_metrics_scope_for_programmatic_auth(self.context, insight)
        if attrs.get("fires_per_breakdown_value") and self.instance is not None and not self.instance.platform_owned:
            raise ValidationError({"fires_per_breakdown_value": [_PER_VALUE_NEEDS_PLATFORM]})
        owner = self.instance.created_by if self.instance else actor
        if self.instance is not None and attrs.get("enabled") is True and not self.instance.enabled:
            try:
                assert_creator_can_run(owner, team, insight)
            except (CreatorLeftOrganizationError, UserAccessControlError) as error:
                raise ValidationError(
                    {"enabled": [f"Can't enable this alert. {describe_owner_unavailable(owner, error)}"]},
                    code=owner_unavailable_code(error),
                ) from error
        try:
            with upgrade_insight(insight):
                validated = validate_alert_write(
                    {key: value for key, value in attrs.items() if key != "insight"},
                    instance=self.instance.validation_state() if self.instance else None,
                    query=insight.query,
                    insight_kind=insight.alertable_query_kind,
                    team=team,
                    actor=actor,
                    owner=owner,
                )
            return {**attrs, **validated}
        except AlertWriteRefused as error:
            raise ValidationError(error.detail, code=error.code) from error


_PER_VALUE_NEEDS_PLATFORM: Final = "This alert can't fire per breakdown value yet."


@frozen
class _PlatformEdit:
    """An edit the platform writes, validated and admitted."""

    validated_data: dict[str, Any]
    # The alert before the edit, which decides whether the edit adds an active real-time alert.
    previous: AlertConfiguration
    enable_now: bool
    snooze_changed: bool


def _apply_platform_edit(
    instance: AlertConfiguration, validated_data: dict, *, threshold_before: dict | None, enable_now: bool
) -> bool:
    """Applies an edit's fields to `instance`, whose threshold the caller already set, and returns whether
    the edit moves the alert's due time, which it then sets on `instance`."""
    evaluation_changed = (instance.threshold.configuration if instance.threshold else None) != threshold_before or any(
        field in validated_data and validated_data[field] != getattr(instance, field)
        for field in ("condition", "config", "skip_weekend", "detector_config", "evaluation_delay_intervals")
    )
    schedule_changed = any(
        field in validated_data and validated_data[field] != getattr(instance, field)
        for field in ("schedule_restriction", "schedule_start_time")
    )
    interval_changed = (
        "calculation_interval" in validated_data
        and validated_data["calculation_interval"] != instance.calculation_interval
    )
    for field, value in validated_data.items():
        setattr(instance, field, value)
    rescheduled = enable_now or evaluation_changed or interval_changed or schedule_changed
    if rescheduled:
        instance.next_check_at = (
            next_check_at_after_schedule_restriction_change(instance) if schedule_changed else timezone.now()
        )
    return rescheduled


def _platform_changes(instance: AlertConfiguration, validated_data: dict, *, threshold_changed: bool) -> dict[str, Any]:
    """The fields an edit applied to `instance` sets, by name, as the platform's edit writers take them."""
    changes: dict[str, Any] = {
        **{field: value for field, value in validated_data.items() if field != "insight"},
        "snoozed_until": instance.snoozed_until,
        "next_check_at": instance.next_check_at,
    }
    if threshold_changed:
        changes["threshold"] = instance.threshold.configuration if instance.threshold else None
        changes["threshold_name"] = instance.threshold.name if instance.threshold else ""
    if "insight" in validated_data:
        changes["insight_id"] = validated_data["insight"].id
    return changes


def _popped_snooze(validated_data: dict) -> tuple[Any, datetime | None]:
    """Takes `snoozed_until` out of the update, as sent (`serializers.empty` when absent) and parsed."""
    param = validated_data.pop("snoozed_until", serializers.empty)
    if param is serializers.empty or param is None:
        return param, None
    return param, relative_date_parse(param, ZoneInfo("UTC"), increase=True, always_truncate=True)


@contextmanager
def _platform_write_errors() -> Iterator[None]:
    try:
        yield
    except PlatformCannotOwn as error:
        raise ValidationError(str(error)) from error
    except InvalidPlatformAlertEdit as error:
        raise ValidationError({error.field_name: str(error)}) from error
    except PlatformAlertCreateRefused as error:
        raise ValidationError(str(error)) from error


class AlertSimulateSerializer(serializers.Serializer):
    evaluation_delay_intervals = serializers.IntegerField(
        min_value=0,
        max_value=100,
        default=0,
        help_text="Skip this many completed insight intervals before simulation, matching live evaluation. "
        "Time-series Trends only; a positive delay requires check_ongoing_interval=false.",
    )
    insight = TeamScopedInsightReferenceField(
        queryset=Insight.objects.all(),
        help_text="Numeric insight ID or saved insight short ID to simulate the detector on.",
    )
    detector_config = DetectorConfigField(
        required=False,
        default=lambda: {
            "type": "zscore",
            "threshold": 0.95,
            "window": 90,
            "preprocessing": {"diffs_n": 1},
        },
        help_text=(
            "Detector configuration to simulate. Omit it to use the default daily z-score detector "
            "(threshold 0.95, window 90, first-difference preprocessing)."
        ),
    )
    # TODO: fold series_index and date_from into a per-kind range on `config` once a second insight
    # kind needs a range knob. They stay flat today because date_from is a preview-only range with
    # no home in the persisted alert config, and trends is the only kind with a range knob — but the
    # duplication (series_index already lives in TrendsAlertConfig) should be removed at that point.
    series_index = serializers.IntegerField(
        default=0,
        help_text="Zero-based index of the series to analyze (trends insights only).",
    )
    date_from = serializers.CharField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Relative date string for how far back to simulate (e.g. '-24h', '-30d', '-4w'). "
        "If not provided, uses the detector's minimum required samples. Trends insights only — a SQL "
        "query's own rows are the series.",
    )
    config = AlertConfigField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Per-insight-kind alert config. For SQL insights, selects the evaluated column and "
        "read direction (last_row/first_row) so the preview matches the alert; ignored for trends.",
    )
    alert = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text="ID of the saved alert this preview is for. The AI detector reads the points that the "
        "alert's earlier AI checks fired on, the same way a live check does. Omit it for a new alert.",
    )

    def validate_insight(self, value):
        _require_insight_viewer_access(self.context, value)
        # Same feature gate as create/update: a flag-gated insight kind must get the gated
        # rejection here too, not fall through to the unsupported-detector error.
        _enforce_alert_feature_flags(self.context, value)
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        with upgrade_insight(attrs["insight"]):
            query = attrs["insight"].query
        try:
            validate_evaluation_delay(query, attrs.get("config"), attrs["evaluation_delay_intervals"])
        except ValueError as err:
            raise ValidationError({"evaluation_delay_intervals": [str(err)]}) from err
        return attrs

    def validate_detector_config(self, value):
        # Same gate as create/update: previewing a flag-gated detector must be rejected the
        # same way saving one is, or the preview becomes the way to use it.
        _enforce_llm_feature_access(self.context, value)
        _enforce_forecast_feature_access(self.context, value)
        return _validate_detector_config(value)


class ForecastSide(models.TextChoices):
    # Labels differ from the logs alert's operator choices, or the two classes would share one schema hash.
    ABOVE = "above", "Above the forecast"
    BELOW = "below", "Below the forecast"


class ForecastSimulationSerializer(serializers.Serializer):
    lower_quantile = serializers.FloatField(help_text="Forecast quantile that `lower` holds, for example 0.05.")
    upper_quantile = serializers.FloatField(help_text="Forecast quantile that `upper` holds, for example 0.95.")
    expected = serializers.ListField(
        child=serializers.FloatField(allow_null=True),
        help_text="Expected value (the 0.5 forecast quantile) for each point. Null for a point that was not "
        "scored: it has fewer than 30 points before it, or it is older than the points the preview scores.",
    )
    lower = serializers.ListField(
        child=serializers.FloatField(allow_null=True),
        help_text="Lower end of the forecast range for each point, at `lower_quantile`. Null for an unscored point.",
    )
    upper = serializers.ListField(
        child=serializers.FloatField(allow_null=True),
        help_text="Upper end of the forecast range for each point, at `upper_quantile`. Null for an unscored point.",
    )
    fired_side = serializers.ListField(
        child=serializers.ChoiceField(choices=ForecastSide.choices, allow_null=True),
        help_text="Side of the forecast that fired for each point: 'above' or 'below'. Null when the point did "
        "not fire or was not scored.",
    )


class BreakdownSimulationResultSerializer(serializers.Serializer):
    label = serializers.CharField(help_text="Breakdown value label.")  # type: ignore[assignment]
    data = serializers.ListField(child=serializers.FloatField(), help_text="Data values for each point.")  # type: ignore[assignment]
    dates = serializers.ListField(child=serializers.CharField(), help_text="Date labels for each point.")
    scores = serializers.ListField(
        child=serializers.FloatField(allow_null=True),
        help_text="Anomaly score for each point.",
    )
    triggered_indices = serializers.ListField(
        child=serializers.IntegerField(), help_text="Indices of points flagged as anomalies."
    )
    triggered_dates = serializers.ListField(
        child=serializers.CharField(), help_text="Dates of points flagged as anomalies."
    )
    total_points = serializers.IntegerField(help_text="Total number of data points analyzed.")
    anomaly_count = serializers.IntegerField(help_text="Number of anomalies detected.")
    sub_detector_scores = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        help_text="Per-sub-detector scores for ensemble detectors.",
    )
    forecast = ForecastSimulationSerializer(
        required=False,
        help_text="Forecast detector only: the one-step forecast of each point, for drawing the expected range.",
    )


class AlertSimulateResponseSerializer(serializers.Serializer):
    evaluation_delay_intervals = serializers.IntegerField(required=False, help_text="Completed intervals skipped.")
    evaluated_interval_start = serializers.CharField(required=False, help_text="Start of the latest eligible interval.")
    evaluated_interval_end = serializers.CharField(
        required=False, help_text="Exclusive end of the latest eligible interval."
    )
    evaluated_interval_timezone = serializers.CharField(required=False, help_text="Project timezone of the interval.")
    data = serializers.ListField(child=serializers.FloatField(), help_text="Data values for each point.")  # type: ignore[assignment]
    dates = serializers.ListField(child=serializers.CharField(), help_text="Date labels for each point.")
    scores = serializers.ListField(
        child=serializers.FloatField(allow_null=True),
        help_text=(
            "Score for each point. Null can mean insufficient data or a valid unscored point. "
            "The AI and forecast detectors have no score, so every point is null in their previews."
        ),
    )
    triggered_indices = serializers.ListField(
        child=serializers.IntegerField(), help_text="Indices of points flagged as anomalies."
    )
    triggered_dates = serializers.ListField(
        child=serializers.CharField(), help_text="Dates of points flagged as anomalies."
    )
    interval = serializers.CharField(
        allow_null=True, help_text="Interval of the trends query (hour, day, week, month)."
    )
    total_points = serializers.IntegerField(help_text="Total number of data points analyzed.")
    anomaly_count = serializers.IntegerField(help_text="Number of anomalies detected.")
    sub_detector_scores = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        help_text="Per-sub-detector scores for ensemble detectors. Each entry has 'type' and 'scores' fields.",
    )
    forecast = ForecastSimulationSerializer(
        required=False,
        help_text="Forecast detector only: the one-step forecast of each point, for drawing the expected range.",
    )
    rationale = serializers.CharField(
        required=False,
        help_text="AI detector only: the model's reason for its verdict on the latest point.",
    )
    kind = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="AI detector only: the shape the model saw at the latest point, or 'none'.",
    )
    breakdown_results = BreakdownSimulationResultSerializer(
        many=True,
        required=False,
        help_text=f"Per-breakdown-value simulation results. Present only when the insight has breakdowns (up to {MAX_DETECTOR_BREAKDOWN_VALUES} values).",
    )


class AlertTestDeliveryResponseSerializer(serializers.Serializer):
    destination_count = serializers.IntegerField(
        help_text="Number of active destinations queued for test delivery or sent a test message."
    )
    email_recipient_count = serializers.IntegerField(help_text="Number of subscribed users sent a test email.")
    failed_delivery_channels = serializers.ListField(
        child=serializers.ChoiceField(choices=("email", "destination")),
        help_text="Configured delivery channels that failed to schedule or send.",
    )


def _analytics_destination_type(destination_type: str | None) -> str | None:
    # pinned: analytics property value, which the alert page has always sent as `microsoft_teams`
    return "microsoft_teams" if destination_type == DestinationType.TEAMS else destination_type


# A PagerDuty row hears firings and resolves, which delivery turns into its trigger and resolve.
_ROW_EVENT_KINDS: dict[DestinationType, tuple[AlertEventKind, ...]] = {
    DestinationType.PAGERDUTY: (AlertEventKind.FIRING, AlertEventKind.RESOLVED),
}


_CUSTOMIZABLE_DESTINATION_TYPES: tuple[DestinationType, ...] = (
    *INSIGHT_ALERT_DESTINATION_TYPES,
    *INSIGHT_ALERT_URL_DESTINATION_TYPES,
    DestinationType.PAGERDUTY,
)


def _insight_destination_configs(
    alert_id: uuid.UUID, alert_name: str | None, data: AlertDestinationData
) -> list[AlertDestinationConfig]:
    """The HogFunctions a new destination of this type gets from the routes that add one."""
    if data["type"] == DestinationType.SLACK:
        return [build_insight_alert_slack_config(alert_id=str(alert_id), alert_name=alert_name, data=data)]
    if data["type"] == DestinationType.PAGERDUTY:
        return build_insight_alert_pagerduty_configs(alert_id=str(alert_id), alert_name=alert_name, data=data)
    return [build_insight_alert_url_config(alert_id=str(alert_id), alert_name=alert_name, data=data)]


class AlertCreateDestinationSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=INSIGHT_ALERT_DESTINATION_TYPES,
        default=DestinationType.SLACK,
        help_text="Destination type. Slack is the only type this endpoint creates.",
    )
    slack_workspace_id = serializers.IntegerField(
        help_text="Integration ID of the Slack workspace to post in. List them with the integrations endpoint."
    )
    slack_channel_id = serializers.CharField(help_text="Slack channel ID to post in, for example C0123456789.")
    slack_channel_name = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Channel name shown on the destination, for example product-alerts.",
    )

    def validate(self, attrs: dict) -> dict:
        data = cast(AlertDestinationData, attrs)
        data["type"] = DestinationType(attrs["type"])
        try:
            validate_destination_data(data, allowed_destination_types=INSIGHT_ALERT_DESTINATION_TYPES)
        except AlertDestinationValidationError as error:
            if error.field:
                raise ValidationError({error.field: error.message})
            raise ValidationError(error.message)

        # The runtime refuses another team's integration anyway, so without this the destination
        # is created and then silently never posts.
        team = self.context["get_team"]()
        if not IntegrationManager.slack.oauth.get_many(team.id, [attrs["slack_workspace_id"]]):
            raise ValidationError({"slack_workspace_id": "Connect this Slack workspace to PostHog first."})
        return attrs


# The labels equal the values, so these share the PagerDutySeverityEnum and PagerDutyRegionEnum
# names that ENUM_NAME_OVERRIDES gives the logs and metrics fields.
PagerDutySeverityChoices = cast(Any, models.TextChoices)(
    "PagerDutySeverityChoices", [(member.name, (member.value, member.value)) for member in PagerDutySeverity]
)
PagerDutyRegionChoices = cast(Any, models.TextChoices)(
    "PagerDutyRegionChoices", [(member.name, (member.value, member.value)) for member in PagerDutyRegion]
)


class AlertCreatePagerDutyDestinationSerializer(serializers.Serializer):
    pagerduty_routing_key = serializers.CharField(
        write_only=True,
        help_text="The 32-character integration key of a PagerDuty Events API v2 integration.",
    )
    pagerduty_severity = serializers.ChoiceField(
        choices=PagerDutySeverityChoices.choices,
        default=DEFAULT_PAGERDUTY_SEVERITY,
        help_text="Severity of the incidents the alert opens.",
    )
    pagerduty_region = serializers.ChoiceField(
        choices=PagerDutyRegionChoices.choices,
        default=DEFAULT_PAGERDUTY_REGION,
        help_text="Region of the PagerDuty account.",
    )

    def validate(self, attrs: dict) -> dict:
        attrs["type"] = DestinationType.PAGERDUTY
        try:
            validate_destination_data(
                cast(AlertDestinationData, attrs), allowed_destination_types=(DestinationType.PAGERDUTY,)
            )
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)
        return attrs


class AlertPagerDutyAvailabilityQuerySerializer(serializers.Serializer):
    calculation_interval = serializers.ChoiceField(
        choices=AlertConfiguration.CALCULATION_INTERVAL_CHOICES,
        help_text="How often the new alert is checked.",
    )
    investigation_agent_enabled = serializers.BooleanField(
        default=False, help_text="Whether the new alert runs the investigation agent."
    )


class AlertPagerDutyAvailabilitySerializer(serializers.Serializer):
    available = serializers.BooleanField(
        help_text="Whether a new alert with these settings can open PagerDuty incidents."
    )


class AlertDestinationResponseSerializer(serializers.Serializer):
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="IDs of the created destination. Pass them to destinations/delete to remove it.",
    )


class AlertCreatedDestinationResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(
        allow_null=True,
        help_text=(
            "The new destination's ID, the `id` that listing the alert's destinations shows. Delete the "
            "destination by passing it in `destination_ids`. Null when the alert is not on the alerts platform, "
            "in which case `hog_function_ids` identifies the destination."
        ),
    )
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text=(
            "HogFunction IDs of the new destination. Empty when the alerts platform checks the alert, since the "
            "platform sends the destination's message itself until someone customizes it."
        ),
    )


class AlertDeleteDestinationSerializer(serializers.Serializer):
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="HogFunction IDs of the destination, as returned when it was created.",
    )
    destination_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text=(
            "Destination IDs from the destinations list or from creating the destination, to delete with their "
            "HogFunctions."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs["hog_function_ids"] and not attrs["destination_ids"]:
            raise ValidationError("Name the destination by `hog_function_ids` or `destination_ids`.")
        return attrs


class AlertCustomizeDestinationSerializer(serializers.Serializer):
    destination_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text="The destination's `id` from the destinations list. Use it for a destination with no HogFunctions.",
    )
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="The destination's `hog_function_ids` from the destinations list, when it has HogFunctions.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["destination_id"] is None and not attrs["hog_function_ids"]:
            raise ValidationError("Name the destination by `destination_id` or `hog_function_ids`.")
        return attrs


class AlertResetDestinationSerializer(serializers.Serializer):
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=MAX_DESTINATION_IDS_PER_DELETE_REQUEST,
        help_text="Every HogFunction of the customized destination, from the destinations list.",
    )


class AlertResetDestinationResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="The destination's new ID on the alerts platform, which now sends it.")


class AlertCreateUrlDestinationSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=INSIGHT_ALERT_URL_DESTINATION_TYPES,
        help_text="Destination type: a Discord or Microsoft Teams channel, or any webhook.",
    )
    webhook_url = serializers.CharField(
        write_only=True,
        help_text="The https URL to send to. Its path and query are a credential, so reads show only the host.",
    )

    def validate(self, attrs: dict) -> dict:
        # Python and the sender parse these differently, so a URL with them could hide its path from redaction.
        if any(character == "\\" or character.isspace() for character in attrs["webhook_url"]):
            raise ValidationError({"webhook_url": "Enter the URL without backslashes or spaces."})
        data = cast(AlertDestinationData, attrs)
        data["type"] = DestinationType(attrs["type"])
        try:
            validate_destination_data(data, allowed_destination_types=INSIGHT_ALERT_URL_DESTINATION_TYPES)
            # The provider's URL rules, which the platform row checks too, also for an alert with no row.
            validate_platform_destination_data(data)
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)
        return attrs


class AlertDestinationListItemSerializer(serializers.Serializer):
    id = serializers.UUIDField(
        allow_null=True,
        help_text=(
            "The destination's ID on the alerts platform. Null for a destination added before the platform kept "
            "one, which `hog_function_ids` identifies instead."
        ),
    )
    hog_function_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="The HogFunctions that send for the destination. Empty once they are gone.",
    )
    type = serializers.ChoiceField(choices=DestinationType.choices, help_text="Notification destination type.")
    enabled = serializers.BooleanField(help_text="Whether the destination sends.")
    hears_firing = serializers.BooleanField(
        help_text="Whether a test delivery reaches the destination, through its HogFunctions or natively."
    )
    message_customized = serializers.BooleanField(
        help_text="Whether someone edited the destination's message, so it no longer sends the standard one."
    )
    slack_workspace_id = serializers.IntegerField(required=False, help_text="Slack workspace integration ID.")
    slack_channel_id = serializers.CharField(required=False, help_text="Slack channel ID.")
    slack_channel_name = serializers.CharField(required=False, help_text="Slack channel name, when it was saved.")
    webhook_url = serializers.CharField(
        required=False, help_text="Webhook URL reduced to scheme and host. The path and query carry the secret."
    )
    pagerduty_routing_key = serializers.CharField(
        required=False, help_text="PagerDuty integration key reduced to its last four characters."
    )
    pagerduty_severity = serializers.ChoiceField(
        choices=PagerDutySeverityChoices.choices, required=False, help_text="Severity of the incidents it opens."
    )
    pagerduty_region = serializers.ChoiceField(
        choices=PagerDutyRegionChoices.choices, required=False, help_text="Region of the PagerDuty account."
    )


class AlertTransferOwnershipSerializer(serializers.Serializer):
    user_uuid = serializers.UUIDField(
        required=False,
        help_text="New owner's user UUID. Must be an active organization member. Defaults to yourself.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        requester = self.context["request"].user
        owner_uuid = attrs.get("user_uuid", requester.uuid)
        if owner_uuid != requester.uuid and not self.context["view"].user_access_control.is_organization_admin:
            raise PermissionDenied(
                "Only an organization admin can assign an alert to another person. "
                "Take ownership yourself or ask an admin to transfer it."
            )
        owner = User.objects.filter(
            uuid=owner_uuid,
            is_active=True,
            organization_membership__organization=self.context["get_organization"](),
        ).first()
        if owner is None:
            raise ValidationError({"user_uuid": "Choose an active member of this organization."})
        attrs["owner"] = owner
        return attrs


class AlertListFiltersSerializer(serializers.Serializer):
    insight_tag = serializers.CharField(required=False, max_length=255)
    has_detector = OptionalBooleanField(required=False)


def _subscriber_emails(alert: AlertConfiguration) -> list[str]:
    """`get_subscribed_users_emails`, read from the subscriber destinations of an alert the platform owns.
    For an alert with no insight row, only subscribers who can still view its insight, as a delivery reaches."""
    if not alert.platform_owned:
        return alert.get_subscribed_users_emails()
    user_ids: Collection[int] = platform_subscriber_ids(team_id=alert.team_id, alert_ids=[alert.id]).get(alert.id, ())
    if alert.has_no_insight_row:
        user_ids = subscribers_with_insight_access(team_id=alert.team_id, configuration_id=alert.id, user_ids=user_ids)
    return list(
        User.objects.filter(
            id__in=user_ids, organization_membership__organization_id=alert.team.organization_id
        ).values_list("email", flat=True)
    )


def _show_platform_subscribers(alerts: list[AlertConfiguration]) -> None:
    """Shows each alert's subscribers as its platform copy names them, in place. An alert the insight
    stack still owns keeps its subscriptions."""
    if not alerts:
        return
    user_ids = platform_subscriber_ids(team_id=alerts[0].team_id, alert_ids=[alert.id for alert in alerts])
    users = User.objects.in_bulk({user_id for ids in user_ids.values() for user_id in ids})
    for alert in alerts:
        if alert.platform_owned:
            alert.platform_subscribers = [users[user_id] for user_id in user_ids.get(alert.id, ()) if user_id in users]  # type: ignore[attr-defined]


def _show_destination_counts(alerts: list[AlertConfiguration]) -> None:
    """Shows each alert's destination count, in place, in one read for the page. A destination counts once:
    its live HogFunctions, or else its platform row, by the rule delivery and a test delivery follow."""
    if not alerts:
        return
    team_id = alerts[0].team_id
    hog_function_counts = active_alert_destination_counts(
        team_id=team_id,
        alert_ids=[str(alert.id) for alert in alerts],
        # A PagerDuty destination is two functions, one per incident event, so it counts once.
        allowed_event_ids=(*INSIGHT_ALERT_EVENT_IDS, INSIGHT_ALERT_INCIDENT_OPENED_EVENT),
    )
    row_counts = standalone_destination_counts(team_id=team_id, public_ids=[alert.id for alert in alerts])
    for alert in alerts:
        alert.destination_count = hog_function_counts.get(str(alert.id), 0) + row_counts.get(alert.id, 0)  # type: ignore[attr-defined]


def _show_copy_settings(alerts: list[AlertConfiguration]) -> set[uuid.UUID]:
    """Shows each moved alert with the settings its copy holds, in place, and returns the ids of the
    alerts that have a copy."""
    rows = {alert.id: alert for alert in alerts if alert.platform_owned and not alert.has_no_insight_row}
    if not rows:
        return set()
    settings_by_id = moved_alert_settings(team_id=next(iter(rows.values())).team_id, alert_ids=list(rows))
    for alert_id, settings in settings_by_id.items():
        rows[alert_id].show_copy_settings(settings)
    # A copy whose creator differs from its row's drops the creator `select_related` loaded, so load them in one query.
    creator_field = AlertConfiguration._meta.get_field("created_by")
    unloaded = [alert for alert in rows.values() if alert.created_by_id and not creator_field.is_cached(alert)]
    creators = User.objects.in_bulk({alert.created_by_id for alert in unloaded})
    for alert in unloaded:
        if (creator := creators.get(alert.created_by_id)) is not None:
            alert.created_by = creator
    return set(settings_by_id)


def _show_platform_status(alerts: list[AlertConfiguration], *, now: datetime) -> None:
    """Shows each alert the platform owns as the platform has it, in place: its settings, snooze, state
    and last check. Its own row stops moving once the insight stack stops checking it."""
    moved = {alert.id: alert for alert in alerts if alert.platform_owned}
    if not moved:
        return
    # Before the state, which reads the snooze.
    _show_copy_settings(list(moved.values()))
    statuses = moved_alert_statuses(
        team_id=next(iter(moved.values())).team_id,
        snoozed_until={alert_id: alert.snoozed_until for alert_id, alert in moved.items()},
        now=now,
    )
    for alert_id, moved_status in statuses.items():
        alert = moved[alert_id]
        if moved_status.runtime is not None:
            apply_platform_state(alert, moved_status.runtime.state)
            alert.next_check_at = moved_status.runtime.next_check_at
            alert.last_notified_at = moved_status.runtime.last_notified_at
            alert.managed_via = moved_status.runtime.managed_via  # type: ignore[attr-defined]
        if moved_status.last_check is not None:
            alert.last_checked_at = moved_status.last_check.checked_at
            # Annotated from the alert's own checks, which stop once the shadow ends.
            alert.last_value = moved_status.last_check.value  # type: ignore[attr-defined]
        elif moved_status.history_unavailable:
            # The row's own last check predates the move, as retrieve's checks would.
            alert.last_checked_at = None
            alert.last_value = None  # type: ignore[attr-defined]


def _viewable_insights(user_access_control: UserAccessControl, team_id: int) -> QuerySet[Insight]:
    """The team's insights the user may view, which gate every read of an alert or its results."""
    return user_access_control.filter_queryset_by_access_level(Insight.objects.filter(team_id=team_id))


class AlertCheckHistoryUnavailable(APIException):
    status_code = 503
    default_code = "alert_check_history_unavailable"
    default_detail = "Couldn't load this alert's check history. Try again in a moment."


@frozen
class _ListKey:
    """What the list sorts and pages one alert on, row or not."""

    rank: float
    created_at: datetime
    id: uuid.UUID
    is_exact: bool
    native: bool


# How many fired checks of one moved alert the list returns for the chart's dots. The window holds a
# check every 15 minutes for a 15-minute alert, and one alert that keeps firing must not fill the response.
MOVED_ALERT_FIRED_CHECKS_LIMIT: Final = 500


# The notebook model, reached through the check's link so this product does not import another's models.
_NOTEBOOK: Final = cast(type[Any], AlertCheck._meta.get_field("investigation_notebook").related_model)


def _as_alert_check(alert: AlertConfiguration, check: MovedAlertCheck) -> AlertCheck:
    # Never saved. It carries what the check serializer shows.
    return AlertCheck(
        id=check.id,
        alert_configuration=alert,
        created_at=check.checked_at,
        calculated_value=check.value,
        condition=alert.condition,
        state=check.state,
        error=({"code": check.error_code} if check.error_code else {}) | {"message": check.error_message}
        if check.error_message
        else None,
        targets_notified={},
        anomaly_scores=list(check.anomaly_scores) or None,
        triggered_points=list(check.triggered_points) or None,
        triggered_dates=list(check.triggered_dates) or None,
        interval=check.interval,
        triggered_metadata=check.triggered_metadata,
        investigation_status=check.investigation_status,
        investigation_verdict=check.investigation_verdict,
        investigation_summary=check.investigation_summary,
        investigation_notebook=_NOTEBOOK(short_id=check.investigation_notebook_short_id)
        if check.investigation_notebook_short_id
        else None,
        notification_suppressed_by_agent=check.notification_suppressed_by_agent,
    )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Optional. Fuzzy match against alert `name` using Postgres trigram word similarity "
                    "(handles typos, transpositions, and prefix-as-you-type). Results are ordered by relevance, "
                    "then creation time. Capped at 200 characters; longer queries return a 400 error."
                ),
            ),
            OpenApiParameter(
                "created_by",
                OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Optional. Restrict results to alerts created by the user with this UUID.",
            ),
            OpenApiParameter(
                "insight_id",
                OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Optional. Restrict results to alerts on this insight ID.",
            ),
            OpenApiParameter(
                "insight_tag",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Optional. Restrict results to alerts whose insight has this tag.",
            ),
            OpenApiParameter(
                "has_detector",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Optional. Restrict results by whether the alert uses anomaly detection.",
            ),
        ],
    ),
)
class AlertViewSet(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    scope_object = "alert"
    # The destinations route reads with GET and adds with POST, so its scope follows the method.
    scope_object_read_actions = ["list", "retrieve", "list_destinations"]
    scope_object_write_actions = ["create", "update", "partial_update", "patch", "destroy", "create_destination"]
    queryset = (
        AlertConfiguration.objects.select_related("team", "insight", "threshold", "created_by")
        .prefetch_related(
            "subscribed_users",
            Prefetch(
                "insight__tagged_items",
                queryset=TaggedItem.objects.select_related("tag"),
                to_attr="prefetched_tags",
            ),
        )
        .order_by("-created_at")
    )
    serializer_class = AlertSerializer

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

    def check_throttles(self, request) -> None:
        # DRF checks permissions first. Reject an unscoped charged request before it
        # consumes the team's shared AI preview quota.
        if self.action == "simulate" and isinstance(request.data, dict):
            _require_write_scope_for_charged_simulation(request, request.data.get("detector_config"))
        super().check_throttles(request)

    def safely_get_queryset(self, queryset) -> QuerySet:
        # Gate on viewer access to the linked insight. Alert read/write access does not imply access
        # to the insight's results (carried in AlertCheck.triggered_metadata / calculated_value), and
        # "alert" isn't an access-control resource — so without this an alert leaks a restricted
        # insight's data via check history, or via a PATCH that omits `insight` (skipping the
        # create-time check). Filtering here covers list, retrieve, update, delete, and the embedded
        # checks, since get_object() resolves detail routes from this queryset.
        queryset = queryset.filter(insight_id__in=self._viewable_insights().values("id"))

        # Read-side twin of the write-side metrics scope gate: a programmatic token without the
        # metrics data scope must not read metric alert results (last_value, check history, breach
        # labels) that a session user scheduled. Filtering here covers list, retrieve, update,
        # delete, and the embedded checks, since get_object() resolves from this queryset.
        # filter-then-exclude-by-id rather than exclude(Q) — NOT over a JSON path is three-valued,
        # so a plain exclude also drops rows whose query lacks the key entirely.
        if _token_lacks_metrics_scope(self.request):
            queryset = queryset.exclude(id__in=queryset.filter(METRICS_INSIGHT_QUERY_FILTER).values("id"))

        latest_check = AlertCheck.objects.filter(alert_configuration=OuterRef("pk")).order_by("-created_at")
        return queryset.annotate(last_value=Subquery(latest_check.values("calculated_value")[:1]))

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        return drop_similar_when_exact_exists(self._filtered_rows(super().filter_queryset(queryset)))

    def _filtered_rows(self, queryset: QuerySet) -> QuerySet:
        """The rows that pass the list's filters on their own values. An alert the platform owns
        passes on its copy's values instead, which `list` reads apart from these."""
        filters = self.request.query_params
        list_filters = AlertListFiltersSerializer(data=filters)
        list_filters.is_valid(raise_exception=True)

        if "insight" in filters:
            queryset = queryset.filter(insight_id=filters["insight"])

        insight_id = filters.get("insight_id")
        if insight_id is not None:
            queryset = queryset.filter(insight_id=insight_id)

        insight_tag = list_filters.validated_data.get("insight_tag")
        if insight_tag:
            queryset = queryset.filter(
                insight__tagged_items__tag__name=tagify(insight_tag),
                insight__tagged_items__tag__team_id=self.team_id,
            )

        has_detector = list_filters.validated_data.get("has_detector")
        if has_detector is not None:
            queryset = queryset.filter(detector_config__isnull=not has_detector)

        created_by = filters.get("created_by")
        if created_by:
            try:
                uuid.UUID(created_by)
            except ValueError:
                raise ValidationError({"created_by": ["Not a valid UUID."]}) from None
            queryset = queryset.filter(created_by__uuid=created_by)

        search = filters.get("search")
        if search:
            if len(search) > MAX_SEARCH_LENGTH:
                raise serializers.ValidationError(
                    {"search": f"Search query must be {MAX_SEARCH_LENGTH} characters or fewer."}
                )
            queryset = self._apply_search(queryset, search)
        return queryset

    @staticmethod
    def _apply_search(queryset: QuerySet, search: str) -> QuerySet:
        return apply_trigram_search(
            queryset,
            search,
            span_prefix="alert.search",
            fields=(NAME_FIELD,),
            tiebreakers=("-created_at",),
        )

    CHECKS_DEFAULT_LIMIT = 5
    CHECKS_MAX_LIMIT = 500

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="checks_date_from",
                type=str,
                required=False,
                description="Relative date string for the start of the check history window (e.g. '-24h', '-7d', '-14d'). Returns checks created after this time. Max retention is 14 days.",
            ),
            OpenApiParameter(
                name="checks_date_to",
                type=str,
                required=False,
                description="Relative date string for the end of the check history window (e.g. '-1h', '-1d'). Defaults to now if not specified.",
            ),
            OpenApiParameter(
                name="checks_limit",
                type=int,
                required=False,
                description="Maximum number of check results to return (default 5, max 500). Applied after date filtering.",
            ),
            OpenApiParameter(
                name="checks_offset",
                type=int,
                required=False,
                description="Number of newest checks to skip (0-based). Use with checks_limit for pagination. Default 0.",
            ),
        ],
    )
    def retrieve(self, request, *args, **kwargs):
        # `Any`, because the serializer reads the page of checks off attributes set on the alert below.
        instance: Any = self._alert_or_native()

        checks_qs = instance.alertcheck_set.select_related("investigation_notebook").order_by("-created_at")

        checks_date_from = request.query_params.get("checks_date_from")
        checks_since = relative_date_parse(checks_date_from, ZoneInfo("UTC")) if checks_date_from else None
        if checks_since is not None:
            checks_qs = checks_qs.filter(created_at__gte=checks_since)

        checks_date_to = request.query_params.get("checks_date_to")
        checks_until = relative_date_parse(checks_date_to, ZoneInfo("UTC")) if checks_date_to else None
        if checks_until is not None:
            checks_qs = checks_qs.filter(created_at__lte=checks_until)

        has_date_filter = checks_date_from or checks_date_to
        raw_limit = request.query_params.get("checks_limit")
        if raw_limit is not None:
            try:
                limit = max(1, min(int(raw_limit), self.CHECKS_MAX_LIMIT))
            except (ValueError, TypeError):
                limit = self.CHECKS_DEFAULT_LIMIT
        else:
            limit = self.CHECKS_MAX_LIMIT if has_date_filter else self.CHECKS_DEFAULT_LIMIT

        raw_offset = request.query_params.get("checks_offset")
        if raw_offset is not None:
            try:
                offset = max(0, int(raw_offset))
            except (ValueError, TypeError):
                offset = 0
        else:
            offset = 0

        _show_platform_status([instance], now=timezone.now())
        _show_platform_subscribers([instance])
        platform_page = None
        if instance.platform_owned:
            try:
                platform_page = moved_alert_check_page(
                    team_id=instance.team_id,
                    alert_id=instance.id,
                    since=checks_since,
                    until=checks_until,
                    limit=limit,
                    offset=offset,
                )
            except MovedAlertHistoryUnavailable:
                # The row's checks stopped at the move. A read that asked for none, like Terraform's, succeeds.
                if has_date_filter or raw_limit is not None or raw_offset is not None:
                    raise AlertCheckHistoryUnavailable from None
                platform_page = MovedAlertCheckPage(total=0, checks=())
        if platform_page is not None:
            instance.checks_total = platform_page.total
            instance.checks = [_as_alert_check(instance, check) for check in platform_page.checks]
        else:
            checks_total = checks_qs.count()
            instance.checks_total = checks_total
            offset = min(offset, checks_total)
            instance.checks = checks_qs[offset : offset + limit]
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def update(self, request, *args, **kwargs):
        try:
            alert = self.get_object()
        except Http404:
            native = self._native_alert()
            if native is None:
                raise
            self.check_object_permissions(request, native)
            alert = native
        else:
            # The serializer validates the edit against this alert, and a moved alert's settings live on its copy.
            _show_copy_settings([alert])
        serializer = self.get_serializer(alert, data=request.data, partial=kwargs.get("partial", False))
        serializer.is_valid(raise_exception=True)
        serializer.save()
        updated = cast(AlertConfiguration, serializer.instance)
        if updated.platform_owned:
            # After the update's transaction, so a slow history read never holds the alert's locks.
            _show_platform_status([updated], now=timezone.now())
            _show_platform_subscribers([updated])
        return Response(self.get_serializer(updated).data)

    def _alert_or_native(self) -> AlertConfiguration:
        """The alert under the URL's id: its insight row, or the platform's alert with no insight row."""
        try:
            return self.get_object()
        except Http404:
            alert = self._native_alert()
            if alert is None:
                raise
            self.check_object_permissions(self.request, alert)
            return alert

    def _viewable_insights(self) -> QuerySet[Insight]:
        """The team's insights the user may view, which gate every alert read."""
        return _viewable_insights(self.user_access_control, self.team_id)

    def _native_alert(self) -> AlertConfiguration | None:
        try:
            alert_id = uuid.UUID(str(self.kwargs[self.lookup_url_kwarg or self.lookup_field]))
        except ValueError:
            return None
        if self._rows_of([alert_id]):
            # A row hidden by the read gates or a list filter is not an alert with no row.
            return None
        view = rowless_insight_alert_view(self.team_id, alert_id)
        alert = AlertConfiguration.from_platform_view(view, team_id=self.team_id) if view is not None else None
        return next(iter(self._readable([alert])), None) if alert is not None else None

    def _rows_of(self, alert_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
        """Which of these ids the team keeps an insight row under, whatever the read gates allow."""
        if not alert_ids:
            return set()
        return set(
            AlertConfiguration.objects.filter(team_id=self.team_id, id__in=list(alert_ids)).values_list("id", flat=True)
        )

    def _readable(self, alerts: Collection[AlertConfiguration]) -> list[AlertConfiguration]:
        """The alerts presented from the platform that pass the read gates `safely_get_queryset` applies
        to a row, on their insight as the platform keeps it."""
        if not alerts:
            return []
        viewable = set(
            self._viewable_insights().filter(id__in={alert.insight_id for alert in alerts}).values_list("id", flat=True)
        )
        lacks_metrics_scope = _token_lacks_metrics_scope(self.request)
        return [
            alert
            for alert in alerts
            if alert.insight_id in viewable
            and not (lacks_metrics_scope and alert.insight.alertable_query_kind == NodeKind.METRICS_QUERY)
        ]

    def _platform_matches(self, *, search: str | None) -> list[NativeConfigurationMatch]:
        """The insight alerts with no insight row, and the copies the platform owns, that pass the
        list's filters and read gates on the platform's values, as `safely_get_queryset` and
        `_filtered_rows` apply them to rows."""
        filters = self.request.query_params
        list_filters = AlertListFiltersSerializer(data=filters)
        list_filters.is_valid(raise_exception=True)
        created_by = filters.get("created_by")
        creator_id = User.objects.filter(uuid=created_by).values_list("id", flat=True).first() if created_by else None
        if created_by and creator_id is None:
            return []
        insight_filter = next(
            (filters[name] for name in ("insight", "insight_id") if filters.get(name) is not None), None
        )
        matches = native_insight_alert_matches(
            self.team_id,
            search=search,
            owned_copies=True,
            insight_id=int(insight_filter) if insight_filter is not None else None,
            created_by_id=creator_id,
        )
        if not matches:
            return []
        insights = self._viewable_insights().filter(id__in={match.source_config.get("insight_id") for match in matches})
        for name in ("insight", "insight_id"):
            if filters.get(name) is not None:
                insights = insights.filter(id=filters[name])
        insight_tag = list_filters.validated_data.get("insight_tag")
        if insight_tag:
            insights = insights.filter(
                tagged_items__tag__name=tagify(insight_tag), tagged_items__tag__team_id=self.team_id
            )
        if _token_lacks_metrics_scope(self.request):
            insights = insights.exclude(
                id__in=insights.filter(
                    Q(query__kind=NodeKind.METRICS_QUERY) | Q(query__source__kind=NodeKind.METRICS_QUERY)
                ).values("id")
            )
        allowed = set(insights.values_list("id", flat=True))
        has_detector = list_filters.validated_data.get("has_detector")
        return [
            match
            for match in matches
            if match.source_config.get("insight_id") in allowed
            and (
                has_detector is None
                or bool((match.source_config.get(SOURCE_CONDITION_KEY) or {}).get("detector")) == has_detector
            )
        ]

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except Http404:
            alert = self._native_alert()
            if alert is None:
                raise
        self.check_object_permissions(request, alert)
        delete_native_insight_alert(team_id=alert.team_id, alert_id=alert.id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_destroy(self, instance: AlertConfiguration) -> None:
        # Before the delete, while the destinations a firing's resolve goes to still exist.
        if instance.platform_owned:
            close_moved_alert_firings(team_id=instance.team_id, alert_id=instance.id)
        # The copy and the alert go together, so a failed delete leaves no moved alert without its copy.
        with transaction.atomic():
            delete_alert_destinations_and_copy(team_id=instance.team_id, alert_id=instance.id)
            super().perform_destroy(instance)

    def list(self, request, *args, **kwargs):
        # An alert with no insight row has no row in the queryset, so the two are merged and paged
        # here, on the sort keys alone, and only the page's alerts are loaded. An alert the platform
        # owns is filtered and sorted on its copy, because its row's settings stop at the move.
        gated = self.get_queryset()
        rows = self._filtered_rows(super().filter_queryset(gated)).exclude(owner=PlatformAlertOwner.PLATFORM)
        searched = "_is_exact" in rows.query.annotations
        keys = [
            _ListKey(rank=score, created_at=created_at, id=alert_id, is_exact=bool(is_exact), native=False)
            for score, created_at, alert_id, is_exact in (
                rows.values_list("_search_score", "created_at", "id", "_is_exact")
                if searched
                else rows.values_list(Value(0.0), "created_at", "id", Value(0))
            )
        ] + [
            _ListKey(
                rank=match.search_score or 0.0,
                created_at=match.created_at,
                id=match.public_id,
                is_exact=bool(match.is_exact),
                native=match.legacy_configuration_id is None,
            )
            for match in self._platform_matches(search=request.query_params.get("search") if searched else None)
        ]
        if searched and any(key.is_exact for key in keys):
            # "Exact matches only, unless there are none", decided over both kinds together.
            keys = [key for key in keys if key.is_exact]
        keys.sort(key=lambda key: (key.rank, key.created_at, key.id), reverse=True)

        page = self.paginate_queryset(keys)
        listed = keys if page is None else page
        loaded: dict[uuid.UUID, AlertConfiguration] = {
            alert.id: alert for alert in gated.filter(id__in=[key.id for key in listed if not key.native])
        }
        native = AlertConfiguration.from_platform_views(
            native_insight_alert_views(self.team_id, [key.id for key in listed if key.native]), team_id=self.team_id
        )
        loaded.update(native)
        # A copy whose row was deleted is listed from the copy, under its row's id, through the same gates.
        unloaded = [key.id for key in listed if not key.native and key.id not in loaded]
        with_rows = self._rows_of(unloaded)
        rowless_copies = owned_copies_by_legacy_id(
            team_id=self.team_id,
            source_kind=SourceKind.INSIGHT,
            legacy_configuration_ids=[alert_id for alert_id in unloaded if alert_id not in with_rows],
        )
        loaded.update(
            (alert.id, alert)
            for alert in self._readable(
                list(AlertConfiguration.from_platform_views(rowless_copies.values(), team_id=self.team_id).values())
            )
        )
        if searched:
            for key in listed:
                if key.id in loaded:
                    loaded[key.id]._is_exact = int(key.is_exact)  # type: ignore[attr-defined]
        # An alert deleted since its key was read drops out of the page rather than failing it.
        alerts = [loaded[key.id] for key in listed if key.id in loaded]
        _show_platform_status(alerts, now=timezone.now())
        _show_platform_subscribers(alerts)
        _show_destination_counts(alerts)

        # Prefetch firing checks for anomaly point display on chart.
        if alerts:
            alert_ids = [a.id for a in alerts]
            moved_at = {alert.id: at for alert in alerts if (at := alert.platform_owned_since) is not None}
            firing_checks = (
                AlertCheck.objects.filter(
                    alert_configuration_id__in=alert_ids,
                    triggered_points__isnull=False,
                )
                .exclude(triggered_points=[])
                # A moved alert's own checks after the move are the shadow's, so the platform's replace them.
                .exclude(
                    reduce(
                        or_,
                        (Q(alert_configuration_id=alert_id, created_at__gte=at) for alert_id, at in moved_at.items()),
                        Q(pk__in=[]),
                    )
                )
                .select_related("investigation_notebook")
                .order_by("-created_at")
            )
            moved_checks = moved_alert_fired_checks(
                team_id=self.team_id,
                moved_at=moved_at,
                not_before=timezone.now() - AlertCheck.RETENTION,
                limit=MOVED_ALERT_FIRED_CHECKS_LIMIT,
            )
            alerts_by_id = {alert.id: alert for alert in alerts}
            checks_by_alert: dict[str, list] = {str(a.id): [] for a in alerts}
            for alert_id, checks in moved_checks.items():
                checks_by_alert[str(alert_id)] = [_as_alert_check(alerts_by_id[alert_id], check) for check in checks]
            for check in firing_checks:
                checks_by_alert.setdefault(str(check.alert_configuration_id), []).append(check)
            for alert in alerts:
                alert.checks = checks_by_alert.get(str(alert.id), [])  # type: ignore[attr-defined]

        if page is not None:
            serializer = self.get_serializer(alerts, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(alerts, many=True)
        return Response(serializer.data)

    @extend_schema(
        request=AlertTransferOwnershipSerializer,
        responses={200: AlertSerializer},
        description=(
            "Take ownership of this alert and enable it. Only organization admins can assign another member. The new owner needs access to its content. Checks run with the owner's "
            "access, so this is how an alert continues after its owner left."
        ),
    )
    @action(detail=True, methods=["POST"], required_scopes=["alert:write"])
    def take_ownership(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        ownership = AlertTransferOwnershipSerializer(data=request.data, context=self.get_serializer_context())
        ownership.is_valid(raise_exception=True)
        try:
            take_alert_ownership(
                team_id=alert.team_id,
                alert_id=alert.id,
                actor=cast(User, request.user),
                owner=ownership.validated_data["owner"],
                was_impersonated=get_was_impersonated(),
                analytics_props=get_request_analytics_properties(request),
                has_metrics_scope=not _token_lacks_metrics_scope(request),
            )
        except AlertConfiguration.DoesNotExist as error:
            raise Http404 from error
        except AlertWriteRefused as error:
            if error.code == "metrics_scope_required":
                raise InsufficientScope(["metrics:read"]) from error
            if error.status_code == 400:
                raise ValidationError(error.detail, code=error.code) from error
            if error.status_code == 403:
                raise PermissionDenied(error.detail) from error
            refusal = APIException(error.detail, code=error.code)
            refusal.status_code = error.status_code
            raise refusal from error
        except LLMDetectorUnavailableError as error:
            raise LLMDetectorUnavailable(str(error)) from error
        updated = self._alert_or_native()
        _show_platform_status([updated], now=timezone.now())
        _show_platform_subscribers([updated])
        return Response(self.get_serializer(updated).data)

    def _alert_watches(self, alert_id: uuid.UUID, insight_id: int) -> bool:
        if AlertConfiguration.objects.filter(team_id=self.team_id, id=alert_id, insight_id=insight_id).exists():
            return True
        view = rowless_insight_alert_view(self.team_id, alert_id)
        native = AlertConfiguration.from_platform_view(view, team_id=self.team_id) if view is not None else None
        return native is not None and native.insight_id == insight_id

    @extend_schema(
        request=None,
        responses={202: AlertTestDeliveryResponseSerializer},
        description="Send a synthetic test notification to subscribed users and every active destination on this alert.",
    )
    # nosemgrep: api-path-underscore -- shipped public API path, a rename breaks clients
    @action(
        detail=True,
        methods=["POST"],
        url_path="test-delivery",
        required_scopes=["alert:write"],
        throttle_classes=[AlertTestDeliveryThrottle],
    )
    def test_delivery(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        destination_count = count_active_alert_destinations(
            team_id=alert.team_id,
            alert_id=str(alert.id),
            allowed_event_ids=INSIGHT_ALERT_EVENT_IDS,
        )
        # The rows the platform sends natively, which no HogFunction stands behind.
        row_count = len(delivery_test_destination_ids(team_id=alert.team_id, public_id=alert.id))
        email_targets = _subscriber_emails(alert)
        if destination_count == 0 and row_count == 0 and not email_targets:
            return Response(
                {"detail": "Add an email recipient or active destination before sending a test."},
                status=status.HTTP_409_CONFLICT,
            )

        failed_delivery_channels: list[str] = []
        successful_email_count = 0
        successful_destination_count = 0
        email_delivery_unavailable = bool(email_targets) and not is_email_available()
        if email_targets:
            try:
                if send_test_alert_email(alert, recipients=email_targets, idempotency_key=str(uuid.uuid4())):
                    successful_email_count = len(email_targets)
                else:
                    failed_delivery_channels.append("email")
            except Exception as error:
                capture_exception(
                    error,
                    additional_properties={"alert_id": str(alert.id), "feature": "alerts", "channel": "email"},
                )
                failed_delivery_channels.append("email")
        if destination_count and trigger_alert_hog_functions(
            alert,
            {
                "breaches": "Test alert from PostHog. No action is needed.",
                "is_test": True,
                "alert_name": f"[TEST] {alert.name}",
            },
        ):
            successful_destination_count = destination_count
        elif destination_count:
            failed_delivery_channels.append("destination")
        if row_count:
            try:
                queue_delivery_test(
                    team_id=alert.team_id,
                    alert_id=alert.id,
                    alert_name=alert.name or "",
                    insight_short_id=alert.insight.short_id,
                )
            except Exception as error:
                capture_exception(
                    error,
                    additional_properties={"alert_id": str(alert.id), "feature": "alerts", "channel": "destination"},
                )
                if "destination" not in failed_delivery_channels:
                    failed_delivery_channels.append("destination")
            else:
                successful_destination_count += row_count

        if successful_email_count == 0 and successful_destination_count == 0:
            detail = (
                "Email delivery is unavailable for this instance. Configure email settings before trying again."
                if email_delivery_unavailable
                else "Unable to start the test delivery. Check the configured channels and try again."
            )
            return Response(
                {"detail": detail},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="insight alert test delivery scheduled",
            properties={
                **get_request_analytics_properties(request),
                "alert_id": str(alert.id),
                "destination_count": successful_destination_count,
                "email_recipient_count": successful_email_count,
                "failed_delivery_channels": failed_delivery_channels,
                "team_id": alert.team_id,
            },
        )
        return Response(
            {
                "destination_count": successful_destination_count,
                "email_recipient_count": successful_email_count,
                "failed_delivery_channels": failed_delivery_channels,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        request=AlertCreateDestinationSerializer,
        responses={201: AlertCreatedDestinationResponseSerializer},
        description=(
            "Send this alert to a Slack channel as well as by email. The workspace must already be "
            "connected to the project. The returned `id` identifies the destination."
        ),
    )
    @action(detail=True, methods=["POST"], url_path="destinations", pagination_class=None)
    def create_destination(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        serializer = AlertCreateDestinationSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = cast(AlertDestinationData, serializer.validated_data)
        return self._create_destination(request, alert, data)

    @extend_schema(
        responses={200: AlertDestinationListItemSerializer(many=True)},
        description=(
            "This alert's notification destinations, one entry per destination, with credential-bearing URL "
            "components removed. Subscribers are listed on the alert instead."
        ),
    )
    @create_destination.mapping.get
    def list_destinations(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        destinations = list_source_destinations(
            team_id=self.team_id,
            public_id=alert.id,
            hog_function_groups=list_alert_destination_groups(
                team_id=self.team_id, alert_id=str(alert.id), allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS
            ),
        )
        customized = customized_alert_destination_ids(
            team_id=self.team_id, alert_id=str(alert.id), allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS
        )
        hearing_firing = owned_alert_destination_ids(
            team_id=self.team_id,
            alert_id=str(alert.id),
            allowed_event_ids=INSIGHT_ALERT_EVENT_IDS,
            hog_function_ids=[i for destination in destinations for i in destination.hog_function_ids],
        )
        tested_rows = delivery_test_destination_ids(team_id=self.team_id, public_id=alert.id)
        return Response(
            AlertDestinationListItemSerializer(
                [
                    {
                        "id": destination.destination_id,
                        "hog_function_ids": list(destination.hog_function_ids),
                        "enabled": destination.enabled,
                        "hears_firing": not hearing_firing.isdisjoint(destination.hog_function_ids)
                        or destination.destination_id in tested_rows,
                        "message_customized": not customized.isdisjoint(destination.hog_function_ids),
                        **redact_platform_destination_data(redact_destination_data(destination.data)),
                    }
                    for destination in destinations
                ],
                many=True,
            ).data
        )

    @extend_schema(
        request=AlertCreateUrlDestinationSerializer,
        responses={201: AlertCreatedDestinationResponseSerializer},
        description=(
            "Send this alert's firings to a Discord or Microsoft Teams channel, or to any webhook. "
            "The returned `id` identifies the destination."
        ),
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path="destinations/webhook",
        required_scopes=["alert:write", "hog_function:write"],
    )
    def create_url_destination(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        serializer = AlertCreateUrlDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = cast(AlertDestinationData, serializer.validated_data)
        return self._create_destination(request, alert, data)

    @extend_schema(
        request=AlertCreatePagerDutyDestinationSerializer,
        responses={201: AlertCreatedDestinationResponseSerializer},
        description=(
            "Open a PagerDuty incident when this alert starts firing, and resolve it when the alert stops. "
            "Only an alert whose pagerduty_available is true can take one. The returned `id` identifies the destination."
        ),
    )
    # The routing key is a target the caller supplies, so an alert-only token cannot add one. A sandboxed agent
    # can hold `alert:write`, and the HogFunction API already asks for `hog_function:write` for the same reach.
    @action(
        detail=True,
        methods=["POST"],
        url_path="destinations/pagerduty",
        required_scopes=["alert:write", "hog_function:write"],
    )
    def create_pagerduty_destination(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        serializer = AlertCreatePagerDutyDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Only the alerts platform sends the incident events these destinations listen on. An alert that
        # moves back to the insight stack keeps its PagerDuty destination, which then stops paging.
        if not alert.platform_owned:
            raise ValidationError({"type": "PagerDuty isn't available for this alert yet."})
        data = cast(AlertDestinationData, serializer.validated_data)
        return self._create_destination(request, alert, data)

    @extend_schema(
        parameters=[AlertPagerDutyAvailabilityQuerySerializer],
        responses={200: AlertPagerDutyAvailabilitySerializer},
        description="Whether a new alert with these settings could open PagerDuty incidents once it is created.",
    )
    @action(detail=False, methods=["GET"], url_path="pagerduty_availability", required_scopes=["alert:read"])
    def pagerduty_availability(self, request, *args, **kwargs):
        query = AlertPagerDutyAvailabilityQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        available = platform_takes_new_alert_with(
            team_id=self.team_id,
            calculation_interval=query.validated_data["calculation_interval"],
            investigation_agent_enabled=query.validated_data["investigation_agent_enabled"],
        )
        return Response(AlertPagerDutyAvailabilitySerializer({"available": available}).data)

    def _create_destination(self, request: Request, alert: AlertConfiguration, data: AlertDestinationData) -> Response:
        user = cast(User, request.user)

        def record(hog_function_ids: tuple[uuid.UUID, ...]) -> StoredAlertDestination | None:
            return record_source_destination(
                team_id=alert.team_id,
                public_id=alert.id,
                data=data,
                event_kinds=_ROW_EVENT_KINDS.get(data["type"], (AlertEventKind.FIRING,)),
                hog_function_ids=hog_function_ids,
                hog_function_groups=list_alert_destination_groups(
                    team_id=alert.team_id, alert_id=str(alert.id), allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS
                ),
                # A rollback that lands after `alert` was read would leave a row nothing sends.
                only_while_platform_owned=not hog_function_ids,
            )

        # A native PagerDuty incident differs from the stock HogFunction's (its key, source and details), and
        # native delivery has no insight legacy webhook body, so these keep HogFunctions until they match.
        sends_from_a_row = (
            alert.platform_owned
            and data["type"] != DestinationType.PAGERDUTY
            and not (
                data["type"] == DestinationType.WEBHOOK
                and keeps_legacy_webhook_body(alert.team) is not False
                and not has_legacy_webhook_body(SourceKind.INSIGHT)
            )
        )
        hog_function_ids: tuple[uuid.UUID, ...] = ()
        try:
            with transaction.atomic():
                # Counted under the alert's lock, so two adds at once cannot both pass the cap: its insight row when it
                # has one, else its platform copy. Counted as the alert's `destination_count` is, so a destination reset
                # to send from its row still counts.
                list(
                    AlertConfiguration.objects.select_for_update(no_key=True)
                    .filter(team_id=alert.team_id, id=alert.id)
                    .values_list("id", flat=True)
                )
                lock_source_configuration(team_id=alert.team_id, public_id=alert.id)
                _show_destination_counts([alert])
                if alert.destination_count >= MAX_DESTINATIONS_PER_ALERT:  # type: ignore[attr-defined]
                    raise ValidationError(
                        f"This alert already has {MAX_DESTINATIONS_PER_ALERT} destinations. Remove one to add another."
                    )
                # A platform alert's destination gets HogFunctions only once someone customizes its message.
                stored = record(()) if sends_from_a_row else None
                # Only the platform sends a row, so an alert it doesn't check sends through HogFunctions.
                if stored is None:
                    hog_function_ids = create_alert_destination_hog_functions(
                        _insight_destination_configs(alert.id, alert.name, data),
                        team_id=alert.team_id,
                        created_by_id=user.id,
                        alert_id=str(alert.id),
                        allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS,
                    )
                    stored = record(hog_function_ids)
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)

        log_destination_changes(
            team_id=alert.team_id,
            alert_id=alert.id,
            actor_id=user.id,
            was_impersonated=is_impersonated(request),
            action="created",
            # A destination with no HogFunctions is logged by its row's id.
            destination_types=dict.fromkeys(
                hog_function_ids or ([stored.id] if stored is not None else []), data["type"]
            ),
        )
        posthoganalytics.capture(
            distinct_id=str(user.distinct_id),
            event="insight alert destination created",
            properties={
                **get_request_analytics_properties(request),
                "alert_id": str(alert.id),
                "team_id": alert.team_id,
                "type": _analytics_destination_type(data["type"]),
            },
        )
        response = AlertCreatedDestinationResponseSerializer(
            {"id": stored.id if stored is not None else None, "hog_function_ids": list(hog_function_ids)}
        )
        return Response(response.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=AlertDeleteDestinationSerializer,
        responses={204: None},
        description="Stop sending this alert to a destination. The alert keeps its email recipients.",
    )
    @action(detail=True, methods=["POST"], url_path="destinations/delete", required_scopes=["alert:write"])
    def delete_destination(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        serializer = AlertDeleteDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        hog_function_ids = serializer.validated_data["hog_function_ids"]
        destination_ids = serializer.validated_data["destination_ids"]

        try:
            with transaction.atomic():
                removed = soft_delete_alert_destinations(
                    team_id=self.team_id,
                    alert_id=str(alert.id),
                    allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS,
                    hog_function_ids=hog_function_ids,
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
                    allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS,
                    hog_function_ids=deleted.copied_hog_function_ids.difference(hog_function_ids),
                )
                if remaining:
                    removed |= soft_delete_alert_destinations(
                        team_id=self.team_id,
                        alert_id=str(alert.id),
                        allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS,
                        hog_function_ids=sorted(remaining, key=str),
                    )
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)

        log_destination_changes(
            team_id=alert.team_id,
            alert_id=alert.id,
            actor_id=request.user.id,
            was_impersonated=is_impersonated(request),
            action="deleted",
            # A destination whose HogFunctions were already gone is logged by its row's id.
            destination_types=(logged := removed or deleted.row_types),
        )

        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="insight alert destination deleted",
            properties={
                **get_request_analytics_properties(request),
                "alert_id": str(alert.id),
                "count": len(logged),
                "team_id": alert.team_id,
                # One destination is removed per request from the alert page; a mixed request names no type.
                "type": _analytics_destination_type(types.pop()) if len(types := set(logged.values())) == 1 else None,
            },
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=AlertCustomizeDestinationSerializer,
        responses={200: AlertDestinationResponseSerializer},
        description=(
            "Make a destination's message editable. A destination that sends the standard message from the "
            "alerts platform gets HogFunctions with that message and stops sending from the platform. A "
            "destination that already has HogFunctions keeps them. Returns the HogFunction IDs to edit."
        ),
    )
    # It writes HogFunctions, which the HogFunction API asks `hog_function:write` for.
    @action(
        detail=True,
        methods=["POST"],
        url_path="destinations/customize",
        required_scopes=["alert:write", "hog_function:write"],
    )
    def customize_destination(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        serializer = AlertCustomizeDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            customized = customize_source_destination(
                team_id=self.team_id,
                alert_id=alert.id,
                allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS,
                allowed_destination_types=_CUSTOMIZABLE_DESTINATION_TYPES,
                destination_id=serializer.validated_data["destination_id"],
                hog_function_ids=serializer.validated_data["hog_function_ids"],
                # An insight destination's events follow from its type, PagerDuty's opens and closes
                # included, so the row's event kinds add nothing.
                build_configs=lambda data, _event_kinds: _insight_destination_configs(alert.id, alert.name, data),
                created_by_id=request.user.id,
            )
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)

        if customized.created:
            log_destination_changes(
                team_id=alert.team_id,
                alert_id=alert.id,
                actor_id=request.user.id,
                was_impersonated=is_impersonated(request),
                action="created",
                destination_types=dict.fromkeys(customized.hog_function_ids, customized.destination_type),
            )
        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="insight alert destination customized",
            properties={
                **get_request_analytics_properties(request),
                "alert_id": str(alert.id),
                "team_id": alert.team_id,
                "type": _analytics_destination_type(customized.destination_type),
                "created": customized.created,
            },
        )
        return Response(
            AlertDestinationResponseSerializer({"hog_function_ids": list(customized.hog_function_ids)}).data
        )

    @extend_schema(
        request=AlertResetDestinationSerializer,
        responses={200: AlertResetDestinationResponseSerializer},
        description=(
            "Send a customized destination's standard message again. Its HogFunctions are deleted, with their "
            "edits, and the alerts platform sends it from then on. Only an alert the alerts platform checks can "
            "be reset."
        ),
    )
    @action(detail=True, methods=["POST"], url_path="destinations/reset", required_scopes=["alert:write"])
    def reset_destination(self, request, *args, **kwargs):
        alert = self._alert_or_native()
        serializer = AlertResetDestinationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            reset = reset_source_destination(
                team_id=self.team_id,
                alert_id=alert.id,
                allowed_event_ids=INSIGHT_ALERT_DESTINATION_EVENT_IDS,
                allowed_destination_types=_CUSTOMIZABLE_DESTINATION_TYPES,
                hog_function_ids=serializer.validated_data["hog_function_ids"],
                row_event_kinds=lambda destination_type: _ROW_EVENT_KINDS.get(
                    destination_type, (AlertEventKind.FIRING,)
                ),
            )
        except AlertDestinationValidationError as error:
            raise as_drf_validation_error(error)

        # The HogFunctions and their edits are gone, and a row sends in their place.
        log_destination_changes(
            team_id=alert.team_id,
            alert_id=alert.id,
            actor_id=request.user.id,
            was_impersonated=is_impersonated(request),
            action="deleted",
            destination_types=dict.fromkeys(reset.retired_hog_function_ids, reset.destination_type),
        )
        log_destination_changes(
            team_id=alert.team_id,
            alert_id=alert.id,
            actor_id=request.user.id,
            was_impersonated=is_impersonated(request),
            action="created",
            destination_types={reset.destination_id: reset.destination_type},
        )
        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="insight alert destination reset",
            properties={
                **get_request_analytics_properties(request),
                "alert_id": str(alert.id),
                "team_id": alert.team_id,
                "type": _analytics_destination_type(reset.destination_type),
            },
        )
        return Response(AlertResetDestinationResponseSerializer({"id": reset.destination_id}).data)

    @extend_schema(
        request=AlertSimulateSerializer,
        responses={
            200: AlertSimulateResponseSerializer,
            503: OpenApiResponse(description="The AI or forecast detector could not reach the model."),
        },
        description=(
            "Simulate a detector on an insight's historical data. No AlertCheck records are created. "
            "The AI and forecast detectors make real model calls, so those modes need the 'alert:write' scope. "
            "The forecast detector scores every point with a one-step forecast from the points before it."
        ),
    )
    # Returns an insight's computed result series, so it requires insight read in addition to
    # alert read — an alert-scoped token must not read insight/query data it isn't scoped for.
    # (Object-level insight viewer access is enforced separately in AlertSimulateSerializer.)
    # An llm detector_config needs alert:write on top of these; see check_throttles.
    @action(
        detail=False,
        methods=["POST"],
        url_path="simulate",
        required_scopes=["alert:read", "insight:read"],
        # Action-level throttles replace the global ones, so the defaults are restated here:
        # a statistical simulation is still a ClickHouse query per call.
        throttle_classes=[
            BurstRateThrottle,
            SustainedRateThrottle,
            AlertLLMSimulationBurstThrottle,
            AlertLLMSimulationSustainedThrottle,
            AlertLLMSimulationDailyThrottle,
        ],
    )
    def simulate(self, request, *args, **kwargs):
        serializer = AlertSimulateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)

        insight = serializer.validated_data["insight"]
        detector_config = serializer.validated_data["detector_config"]
        series_index = serializer.validated_data["series_index"]
        date_from = serializer.validated_data.get("date_from")
        config = serializer.validated_data.get("config")
        alert_id = serializer.validated_data.get("alert")
        # The alert's earlier checks go into the prompt, so it must watch the insight the caller was
        # authorized for, not another one the caller may not view.
        if alert_id is not None and not self._alert_watches(alert_id, insight.id):
            raise ValidationError({"alert": ["Alert not found."]})

        try:
            result = simulate_detector_on_insight(
                insight=insight,
                team=self.team,
                detector_config=detector_config,
                series_index=series_index,
                date_from=date_from,
                user=cast(User, request.user),
                config=config,
                is_agent_billable=not is_impersonated(request),
                evaluation_delay_intervals=serializer.validated_data["evaluation_delay_intervals"],
                alert_id=alert_id,
            )
        except (ValueError, IndexError, AlertExtractionError, DelayedEvaluationUnavailable) as e:
            raise ValidationError(str(e))
        except LLMDetectorPausedError as e:
            # A 503 tells the user to try again in a moment, which cannot help until access or credits return.
            raise ValidationError(str(e))
        except LLMDetectorError as e:
            capture_exception(e)
            if isinstance(e, ForecastDetectorUnavailableError):
                raise LLMDetectorUnavailable(FORECAST_PREVIEW_UNAVAILABLE_MESSAGE)
            raise LLMDetectorUnavailable()
        except RuntimeError:
            raise ValidationError("Simulation failed: unable to compute results for this insight.")

        response_serializer = AlertSimulateResponseSerializer(result)
        return Response(response_serializer.data)


# Set in the serializer context once every embedded alert of a page has been shown.
_ALERTS_SHOWN: Final = "alerts_shown"


def _show_alerts(alerts: list[AlertConfiguration]) -> None:
    _show_platform_status(alerts, now=timezone.now())
    _show_platform_subscribers(alerts)
    _show_destination_counts(alerts)


class _ShownAlertsSerializer(serializers.ListSerializer):
    """A threshold's alerts, each the platform owns shown as the alert API shows it."""

    def to_representation(self, data: Any) -> list[Any]:
        alerts = list(data.all() if isinstance(data, Manager) else data)
        if not self.context.get(_ALERTS_SHOWN):
            _show_alerts(alerts)
        return super().to_representation(alerts)


class _ThresholdsSerializer(serializers.ListSerializer):
    """A page of thresholds, whose embedded alerts are shown in one pass, so the platform reads once
    per page rather than once per threshold."""

    def to_representation(self, data: Any) -> list[Any]:
        thresholds = list(data.all() if isinstance(data, Manager) else data)
        _show_alerts([alert for threshold in thresholds for alert in threshold.alertconfiguration_set.all()])
        self.context[_ALERTS_SHOWN] = True
        return super().to_representation(thresholds)


class ThresholdWithAlertSerializer(ThresholdSerializer):
    alerts = _ShownAlertsSerializer(child=AlertSerializer(), read_only=True, source="alertconfiguration_set")

    class Meta(ThresholdSerializer.Meta):
        fields = [*ThresholdSerializer.Meta.fields, "alerts"]
        read_only_fields = [*ThresholdSerializer.Meta.read_only_fields, "alerts"]
        list_serializer_class = _ThresholdsSerializer


class ThresholdViewSet(TeamAndOrgViewSetMixin, viewsets.ReadOnlyModelViewSet):
    scope_object = "alert"
    queryset = Threshold.objects.all()
    serializer_class = ThresholdWithAlertSerializer

    def safely_get_queryset(self, queryset) -> QuerySet:
        # Thresholds embed full alerts (including check values), so they get the same read-side
        # metrics scope gate as the alerts endpoints. Same null-safe filter-then-exclude shape.
        if _token_lacks_metrics_scope(self.request):
            queryset = queryset.exclude(id__in=queryset.filter(METRICS_INSIGHT_QUERY_FILTER).values("id"))
        # The embedded alerts carry the insight's results, as the alert API's do, so the same gate on
        # viewer access to the insight applies.
        viewable = _viewable_insights(self.user_access_control, self.team_id)
        # An alert can move to another insight and keep its threshold, so each embedded alert passes
        # the same gates on its own insight. Prefetched, so the page's alerts are the same objects its
        # thresholds then serialize.
        # Platform-owned alerts list from their copies, which hold the current threshold.
        insight_owned = self._readable_alerts().exclude(owner=PlatformAlertOwner.PLATFORM)
        return queryset.filter(
            insight_id__in=viewable.values("id"), id__in=insight_owned.values("threshold_id")
        ).prefetch_related(Prefetch("alertconfiguration_set", queryset=insight_owned))

    def _readable_alerts(self) -> QuerySet[AlertConfiguration]:
        alerts = AlertConfiguration.objects.filter(
            insight_id__in=_viewable_insights(self.user_access_control, self.team_id).values("id")
        )
        if _token_lacks_metrics_scope(self.request):
            alerts = alerts.exclude(id__in=alerts.filter(METRICS_INSIGHT_QUERY_FILTER).values("id"))
        return alerts

    @extend_schema(description="The insight's thresholds, each with the alerts that use it.")
    def list(self, request, *args, **kwargs):
        # Paged in memory, because thresholds held only by the platform have no row to page on. An
        # insight has as many thresholds as alerts at most.
        thresholds = [*self.filter_queryset(self.get_queryset()), *self._platform_only_thresholds()]
        thresholds.sort(key=lambda threshold: (threshold.created_at, threshold.id))
        page = self.paginate_queryset(thresholds)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(thresholds, many=True).data)

    @extend_schema(description="One of the insight's thresholds, with the alerts that use it.")
    def retrieve(self, request, *args, **kwargs):
        try:
            return super().retrieve(request, *args, **kwargs)
        except Http404:
            ids = {str(kwargs.get("pk")), *self._alert_ids_by_row_threshold(str(kwargs.get("pk")))}
            held = next((t for t in self._platform_only_thresholds() if str(t.id) in ids), None)
            if held is None:
                raise
            return Response(self.get_serializer(held).data)

    def _alert_ids_by_row_threshold(self, pk: str) -> builtins.list[str]:
        """The platform-owned alerts whose row still names this threshold row. The alert API shows that row's
        id until the row is deleted, so it keeps finding the alert's threshold here."""
        try:
            threshold_id = uuid.UUID(pk)
        except ValueError:
            return []
        alerts = self._readable_alerts().filter(owner=PlatformAlertOwner.PLATFORM, threshold_id=threshold_id)
        return [str(alert_id) for alert_id in alerts.values_list("id", flat=True)]

    def _platform_only_thresholds(self) -> builtins.list[Threshold]:
        """The thresholds of this insight's alerts that the platform owns, read from their copies, with or
        without an insight row. Each carries its alert's id."""
        raw_insight_id = str(self.parents_query_dict.get("insight_id"))
        if not raw_insight_id.isdigit():
            return []
        insight_id = int(raw_insight_id)
        # The row's threshold is loaded only for its name, which a copy made before it stored names lacks.
        moved = list(
            self._readable_alerts()
            .filter(insight_id=insight_id, owner=PlatformAlertOwner.PLATFORM)
            .select_related("team", "insight", "created_by", "threshold")
        )
        _show_copy_settings(moved)
        alerts = []
        for alert in moved:
            if alert.threshold is None:
                continue
            # One id whether or not the row has a threshold, so deleting the legacy rows keeps the listing.
            alert.threshold.id = alert.id
            alert.threshold.created_at = alert.created_at
            alerts.append(alert)
        # Also the copies whose rows are gone; the rows still here were read above.
        native_ids = native_insight_alert_ids_by_insight(
            self.team_id, [insight_id], row_ids=[alert.id for alert in moved]
        ).get(insight_id, [])
        if native_ids and self._readable_insight(insight_id):
            views = native_insight_alert_views(self.team_id, native_ids, owned_copies=True)
            # A copy whose row survives on an insight the read gates hide stays hidden with its row.
            rows = set(
                AlertConfiguration.objects.filter(
                    team_id=self.team_id,
                    id__in=[view.legacy_configuration_id for view in views if view.legacy_configuration_id],
                ).values_list("id", flat=True)
            )
            views = tuple(view for view in views if view.legacy_configuration_id not in rows)
            # An alert with no insight row is shown with a placeholder threshold; only a held one is listed.
            # A view that moved to another insight since the lookup was not checked against this one.
            held = [
                view
                for view in views
                if view.source_config.get("insight_id") == insight_id
                and (view.source_config.get(SOURCE_CONDITION_KEY) or {}).get("threshold")
            ]
            alerts += AlertConfiguration.from_platform_views(held, team_id=self.team_id).values()
        thresholds = []
        for alert in alerts:
            threshold = alert.threshold
            assert threshold is not None
            threshold._prefetched_objects_cache = {"alertconfiguration_set": [alert]}  # type: ignore[attr-defined]
            thresholds.append(threshold)
        return thresholds

    def _readable_insight(self, insight_id: int) -> bool:
        insights = _viewable_insights(self.user_access_control, self.team_id).filter(id=insight_id)
        if _token_lacks_metrics_scope(self.request):
            insights = insights.exclude(
                id__in=insights.filter(
                    Q(query__kind=NodeKind.METRICS_QUERY) | Q(query__source__kind=NodeKind.METRICS_QUERY)
                ).values("id")
            )
        return insights.exists()
