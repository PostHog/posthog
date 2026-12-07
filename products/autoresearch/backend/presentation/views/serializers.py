import re
import json
import math
from dataclasses import replace
from typing import Any

import structlog
from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema_field, extend_schema_serializer
from rest_framework import serializers
from rest_framework.fields import empty
from rest_framework.request import Request
from rest_framework_dataclasses.serializers import DataclassSerializer

from posthog.api.shared import UserBasicSerializer
from posthog.models import User
from posthog.models.integer_field_bounds import INTEGER_FIELD_MAX, INTEGER_FIELD_MIN
from posthog.permissions import get_authenticator_scopes

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.autoresearch.backend.facade import api
from products.autoresearch.backend.facade.contracts import (
    ActionTarget,
    AgentModelOption,
    AgentModelOptions,
    AgentReasoningEffortOption,
    AutoresearchConflict,
    Iteration,
    IterationTrailEntry,
    LiveTrainingRun,
    Model,
    Pipeline,
    PipelineWrite,
    PredictionCoverage,
    ProjectLimits,
    RealizedAucPoint,
    ResearchEvidence,
    Run,
    Suggestion,
    TrainingRun,
    TrainingTrendPoint,
)

logger = structlog.get_logger(__name__)

POPULATION_KINDS = api.POPULATION_KINDS

# (value, label) pairs, not bare values: drf-spectacular builds each enum component's name and
# its label list from them, and `ENUM_NAME_OVERRIDES` matches on the value set.
PIPELINE_STATUS_CHOICES = api.PIPELINE_STATUS_CHOICES
TEMPLATE_KEY_CHOICES = api.TEMPLATE_KEY_CHOICES
VALIDATION_WARNING_CODES = api.VALIDATION_WARNING_CODES
VALIDATION_ERROR_CODE_CHOICES = api.VALIDATION_ERROR_CODE_CHOICES
MODEL_ROLE_CHOICES = api.MODEL_ROLE_CHOICES
RUN_STATUS_CHOICES = api.RUN_STATUS_CHOICES
RUN_TYPE_CHOICES = api.RUN_TYPE_CHOICES
BASE_RATE_SOURCE_CHOICES = api.BASE_RATE_SOURCE_CHOICES
LIMIT_SOURCE_CHOICES = api.LIMIT_SOURCE_CHOICES
TRAINING_RUN_STATUS_CHOICES = api.TRAINING_RUN_STATUS_CHOICES
KICKOFF_REASON_CHOICES = api.KICKOFF_REASON_CHOICES
TRAINING_RUN_VERDICT_CHOICES = api.TRAINING_RUN_VERDICT_CHOICES
RESEARCH_INTERVAL_DAYS_CHOICES = api.RESEARCH_INTERVAL_DAYS_CHOICES
TRAINING_PHASE_CHOICES = api.TRAINING_PHASE_CHOICES
RESEARCH_MODE_CHOICES = api.RESEARCH_MODE_CHOICES
RESEARCH_MODE_SOURCE_CHOICES = api.RESEARCH_MODE_SOURCE_CHOICES
ITERATION_STATUS_CHOICES = api.ITERATION_STATUS_CHOICES
SUGGESTION_PRIORITY_CHOICES = api.SUGGESTION_PRIORITY_CHOICES
SUGGESTION_STATUS_CHOICES = api.SUGGESTION_STATUS_CHOICES
SUGGESTION_SOURCE_CHOICES = api.SUGGESTION_SOURCE_CHOICES

TARGET_EVENT_MAX_LENGTH = 255
AGENT_DESCRIPTION_MAX_LENGTH = 2000
ITERATION_SUMMARY_MAX_LENGTH = 300
RUN_READER_SUMMARY_MAX_LENGTH = 600
HEADLINE_MAX_LENGTH = 60
VERDICT_REASON_MAX_LENGTH = 300
VERDICT_NEXT_RUN_IN_DAYS_MAX = 365
NEXT_STEPS_MAX_ITEMS = 5
NEXT_STEP_MAX_LENGTH = 80
OBJECT_JSON_MAX_BYTES = 64 * 1024
MODEL_SPEC_MAX_BYTES = 4 * 1024
OUTPUT_PERSON_PROPERTY_MAX_LENGTH = 255
MAX_TOP_FEATURES = api.MAX_TOP_FEATURES
FEATURE_DIRECTION_CHOICES = api.FEATURE_DIRECTION_CHOICES
FEATURE_NAME_MAX_LENGTH = 200
EXPLANATION_TEXT_MAX_LENGTH = 500

# The target event is interpolated into the sandboxed training agent's prompt brief, so reject
# characters that could break out of it (control chars incl. newlines, backticks, template braces)
# while keeping real event names ('$pageview', 'signed up', 'app.download-file') valid.
_FORBIDDEN_TARGET_EVENT_CHARS = re.compile(r"[\x00-\x1f\x7f`{}]")

_OUTPUT_PERSON_PROPERTY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_$.\-]*$")

# Resolving an action target reveals whether the id exists and its name, so a scoped token needs a read scope.
_ACTION_READ_SCOPES = ("action:read", "action:write", "*")


def _validate_target_event_value(value: str, *, error_key: str) -> None:
    if len(value) > TARGET_EVENT_MAX_LENGTH:
        raise serializers.ValidationError(
            {error_key: f"Target event names are limited to {TARGET_EVENT_MAX_LENGTH} characters."}
        )
    if _FORBIDDEN_TARGET_EVENT_CHARS.search(value):
        raise serializers.ValidationError(
            {error_key: "Target event names cannot contain control characters, backticks, or braces."}
        )


def validate_event_target(target_event: str, *, error_key: str) -> None:
    """The rules creation applies to an event target: not the product's own event, and safe to place in
    the training agent's prompt brief. Template resolution applies them so its result is one creation accepts."""
    if target_event == api.PREDICTION_EVENT_NAME:
        raise serializers.ValidationError(
            {error_key: f"'{api.PREDICTION_EVENT_NAME}' is the event this product emits, so it cannot be a target."}
        )
    _validate_target_event_value(target_event, error_key=error_key)


def has_action_scope(request: Request | None) -> bool:
    scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
    return scopes is None or any(scope in scopes for scope in _ACTION_READ_SCOPES)


def require_action_scope(request: Request | None) -> None:
    if not has_action_scope(request):
        raise serializers.ValidationError({"target_definition": "An action target needs the action:read scope."})


def _require_action_viewer_access(request: Request | None, action: ActionTarget) -> None:
    if request is None or not isinstance(request.user, User):
        return
    if not authorization.check(
        resource=Resource(
            type=ResourceType.ACTION,
            id=str(action.id),
            project_id=action.team_id,
            created_by_id=action.created_by_id,
        ),
        action=Action.VIEW,
        subject=Subject(user_id=request.user.id),
    ):
        raise serializers.ValidationError(
            {
                "target_definition": "You need viewer access to this action to predict it. Ask for access or pick another action."
            }
        )


def resolve_target(
    *,
    team: Any,
    target_event: str,
    target_definition: dict[str, Any] | None,
    request: Request | None = None,
    stored_action_id: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """
    Validate and normalize a prediction target, returning (target_event, target_definition).

    Two shapes:
      - event target → target_event must be non-empty; the definition is normalized to
        ``{"type": "event"}``. Any other event-shaped definition (e.g. one carrying filters)
        is rejected — the labeler only compiles the bare event and action shapes, so accepting
        filters here would silently ignore them.
      - action target → ``{"type": "action", "action_id": N}``. The action must belong to
        ``team`` (IDOR guard). target_event is backfilled from the action name when not
        supplied, so display and output-person-property derivation keep working unchanged.

    The resolved event is bounded and charset-checked in both branches — an action name can be
    longer (400 chars) and freer than target_event's field validation allows, and the value ends
    up in the training agent's prompt brief.

    Both branches refuse the product's own ``autoresearch_prediction`` event, as the event
    itself or as an action step that can match it: the labeler and online validation exclude
    it from every scan, so such a target would never be observed as an outcome.

    Raises serializers.ValidationError on a missing/foreign action, an empty event target, an
    unsupported definition shape, an unsafe/oversized resolved event, or a target that names
    the prediction event.
    """
    definition = target_definition or {}
    if definition.get("type") == "action":
        action_id = definition.get("action_id")
        if not isinstance(action_id, int) or isinstance(action_id, bool) or action_id < 1:
            raise serializers.ValidationError(
                {"target_definition": "Action target requires a positive integer 'action_id'."}
            )
        require_action_scope(request)
        try:
            action = api.resolve_action_target(team.project_id, action_id)
        except (api.PipelineNotFound, api.InvalidTarget) as exc:
            raise serializers.ValidationError({"target_definition": str(exc)}) from exc
        if action.id != stored_action_id:
            _require_action_viewer_access(request, action)
        resolved_event = target_event or action.name or f"action_{action.id}"
        _validate_target_event_value(resolved_event, error_key="target_event" if target_event else "target_definition")
        return resolved_event, {"type": "action", "action_id": action.id}

    if not target_event:
        raise serializers.ValidationError(
            {"target_event": "Provide a target_event, or an action target via target_definition."}
        )
    if definition and (definition.get("type") != "event" or set(definition) != {"type"}):
        raise serializers.ValidationError(
            {
                "target_definition": (
                    'Unsupported target_definition. Pass {"type": "action", "action_id": N} to predict an action, '
                    "or omit target_definition to predict target_event. Event filters are not supported."
                )
            }
        )
    validate_event_target(target_event, error_key="target_event")
    return target_event, {"type": "event"}


# ── Typed schema wrappers for JSONField -----------------------------------


class ObjectJSONField(serializers.JSONField):
    """A JSON object the agent writes and Postgres stores.

    The schema says object, so a list or scalar is a 400 here rather than a 500 downstream. The
    value is re-encoded because ``STRICT_JSON`` is off: a nested NaN or a NUL character parses
    fine and then fails the ``jsonb`` insert, and the encoded size is capped because the
    object rides along on every iteration and comes back in every run and history response.
    """

    max_bytes = OBJECT_JSON_MAX_BYTES

    def to_internal_value(self, data: Any) -> Any:
        value = super().to_internal_value(data)
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        try:
            # UTF-8 refuses the unpaired surrogate that a "\\ud800" escape parses to.
            encoded = json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except ValueError as exc:
            raise serializers.ValidationError(
                "Must not contain NaN, infinite numbers or unpaired surrogate characters."
            ) from exc
        if b"\\u0000" in encoded:
            raise serializers.ValidationError("Must not contain NUL characters.")
        if len(encoded) > self.max_bytes:
            raise serializers.ValidationError(f"Must be at most {self.max_bytes} bytes as JSON.")
        return value


class FiniteFloatField(serializers.FloatField):
    """A float that refuses NaN and infinity.

    DRF coerces the strings "NaN" and "Infinity" to floats that pass every min/max check, and
    Postgres ranks NaN above every finite score, so an unchecked NaN would win champion selection.
    """

    def to_internal_value(self, data: Any) -> float:
        if isinstance(data, bool):
            raise serializers.ValidationError("Must be a number, not a boolean.")
        try:
            value = super().to_internal_value(data)
        except OverflowError as exc:
            # float() raises this, not ValueError, on an integer past the float range.
            raise serializers.ValidationError("Must be a finite number.") from exc
        if not math.isfinite(value):
            raise serializers.ValidationError("Must be a finite number.")
        return value


class CutTextField(serializers.CharField):
    """Optional one-line text. Collapses whitespace and cuts to `cut_length`, so long text never fails a run."""

    def __init__(self, *, cut_length: int, **kwargs: Any) -> None:
        self.cut_length = cut_length
        kwargs.setdefault("required", False)
        kwargs.setdefault("allow_null", True)
        kwargs.setdefault("allow_blank", True)
        super().__init__(**kwargs)

    def to_internal_value(self, data: Any) -> str:
        value = " ".join(super().to_internal_value(data).split())
        return value[: self.cut_length].rstrip()


class HeadlineField(CutTextField):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(cut_length=HEADLINE_MAX_LENGTH, **kwargs)


class DropInvalidMixin(serializers.Field):
    """Reads an invalid value as null instead of rejecting the request, so a bad verdict never fails a run."""

    def to_internal_value(self, data: Any) -> Any:
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError:
            logger.info("autoresearch_verdict_field_dropped", field=self.field_name)
            return None


class VerdictField(DropInvalidMixin, serializers.ChoiceField):
    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("required", False)
        kwargs.setdefault("allow_null", True)
        super().__init__(choices=TRAINING_RUN_VERDICT_CHOICES, **kwargs)

    def to_internal_value(self, data: Any) -> Any:
        return super().to_internal_value(data.strip().lower() if isinstance(data, str) else data)


class VerdictReasonField(DropInvalidMixin, CutTextField):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(cut_length=VERDICT_REASON_MAX_LENGTH, **kwargs)


class VerdictNextRunInDaysField(DropInvalidMixin, serializers.IntegerField):
    """Days until the next run is worth it. Below 1 reads as null, and a longer interval is cut to the maximum."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("required", False)
        kwargs.setdefault("allow_null", True)
        super().__init__(**kwargs)

    def to_internal_value(self, data: Any) -> int | None:
        if isinstance(data, bool):
            return None
        value = super().to_internal_value(data)
        if value is None or value < 1:
            return None
        return min(value, VERDICT_NEXT_RUN_IN_DAYS_MAX)


@extend_schema_field(
    {
        "oneOf": [
            {
                "type": "object",
                "title": "EventTarget",
                "description": "Predict target_event. The default when target_definition is omitted.",
                "properties": {"type": {"type": "string", "enum": ["event"]}},
                "required": ["type"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "title": "ActionTarget",
                "description": "Predict a PostHog action in this project.",
                "properties": {
                    "type": {"type": "string", "enum": ["action"]},
                    "action_id": {"type": "integer", "minimum": 1, "description": "ID of the action to predict."},
                },
                "required": ["type", "action_id"],
                "additionalProperties": False,
            },
        ],
        "description": (
            'Target definition. Two supported shapes: {"type": "event"} (predict target_event; the default) '
            'or {"type": "action", "action_id": N} (predict a PostHog action). Event filters are not supported.'
        ),
        "example": {"type": "event"},
    }
)
class TargetDefinitionField(serializers.JSONField):
    def to_internal_value(self, data: Any) -> Any:
        value = super().to_internal_value(data)
        if not isinstance(value, dict):
            raise serializers.ValidationError(
                'Target definition must be an object, e.g. {"type": "event"} or {"type": "action", "action_id": N}.'
            )
        return value


# Required keys per semantic population kind, mirrored by the compiler in
# dataset/labeling.py (_build_population_kind_conditions). Validated here so an
# uncompilable spec is rejected at creation instead of failing at query time.
_POPULATION_KIND_REQUIRED_DAYS: dict[str, str | None] = {
    "performed_event_within_days": "days",
    "person_first_seen_within_days": "days",
    "active_not_performed_target": "active_within_days",
    "ever_performed_event": None,
    "ever_performed_target": None,
}
_POPULATION_KIND_REQUIRES_EVENT = frozenset({"ever_performed_event"})
_POPULATION_DAYS_MAX = 730
# Every filter and list-valued operand becomes a bound parameter in several HogQL queries, so bound the body first.
_POPULATION_FILTERS_MAX = 20
_POPULATION_FILTER_VALUES_MAX = 200


@extend_schema_field(
    {
        "type": "object",
        "description": (
            "Population definition. Two shapes: a property filter object "
            '({"properties": [{"key": ..., "type": "person"|"event", "operator": ..., "value": ...}]}) '
            'or a semantic spec ({"kind": ..., ...}) as returned by autoresearch-resolve-template-create. '
            "Supported kinds: 'performed_event_within_days' (did event, or any event, in last 'days' days), "
            "'person_first_seen_within_days' (first seen within 'days' days), "
            "'active_not_performed_target' (any event in last 'active_within_days' days and has not done the "
            "pipeline's target), "
            "'ever_performed_event' (did 'event' at least once in the training lookback window), "
            "'ever_performed_target' (did the pipeline's target at least once in the training lookback window). "
            "Use {} for all identified users."
        ),
        "example": {"properties": [{"key": "email", "type": "person", "operator": "is_set"}]},
    }
)
class PopulationDefinitionField(serializers.JSONField):
    def to_internal_value(self, data: Any) -> Any:
        value = super().to_internal_value(data)
        if not isinstance(value, dict):
            raise serializers.ValidationError("Population must be an object. Use {} for all identified users.")
        properties = value.get("properties")
        if properties is not None and (
            not isinstance(properties, list) or any(not isinstance(p, dict) for p in properties)
        ):
            raise serializers.ValidationError("Population 'properties' must be a list of filter objects.")
        if properties and len(properties) > _POPULATION_FILTERS_MAX:
            raise serializers.ValidationError(
                f"A population can have at most {_POPULATION_FILTERS_MAX} property filters."
            )
        for prop in properties or []:
            operand = prop.get("value")
            if isinstance(operand, list) and len(operand) > _POPULATION_FILTER_VALUES_MAX:
                raise serializers.ValidationError(
                    f"A property filter can list at most {_POPULATION_FILTER_VALUES_MAX} values."
                )
        kind = value.get("kind")
        if kind is None:
            return value
        if kind not in POPULATION_KINDS:
            raise serializers.ValidationError(
                f"Unknown population kind '{kind}'. Supported kinds: {', '.join(sorted(POPULATION_KINDS))}."
            )
        days_key = _POPULATION_KIND_REQUIRED_DAYS[kind]
        if days_key is not None:
            days = value.get(days_key)
            if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= _POPULATION_DAYS_MAX:
                raise serializers.ValidationError(
                    f"Population '{days_key}' must be a whole number between 1 and {_POPULATION_DAYS_MAX}."
                )
        if kind in _POPULATION_KIND_REQUIRES_EVENT:
            event = value.get("event")
            if not event or not isinstance(event, str):
                raise serializers.ValidationError(
                    f"Population kind '{kind}' needs an 'event' naming the event it applies to."
                )
        return value


@extend_schema_field(
    {
        "type": "object",
        "description": (
            "Portable recipe artifact. Contains feature_sql (HogQL), feature_transforms, "
            "model_class, model_params, fit_signature, trained_on, holdout_score, and agent_description."
        ),
        "example": {
            "feature_sql": "SELECT a.person_id AS distinct_id, countIf(e.event='$pageview') AS pageviews_30d FROM {anchors} a LEFT JOIN events e ON e.person_id = a.person_id AND e.timestamp < fromUnixTimestamp(a.cutoff_ts) GROUP BY a.person_id",
            "feature_transforms": [],
            "model_class": "sklearn.linear_model.LogisticRegression",
            "model_params": {"C": 1.0, "max_iter": 200},
            "fit_signature": "abc123",
            "trained_on": "2026-04-01 to 2026-05-01",
            "holdout_score": 0.72,
            "agent_description": "Stub recipe: universal engagement features",
        },
    }
)
class ModelRecipeField(serializers.JSONField):
    pass


class FeatureImportanceSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=FEATURE_NAME_MAX_LENGTH,
        help_text="Feature column name, as returned by the feature SQL.",
    )
    importance = serializers.FloatField(
        min_value=0,
        help_text="Non-negative importance, for example the mean holdout AUC drop when the feature is shuffled.",
    )
    direction = serializers.ChoiceField(
        choices=FEATURE_DIRECTION_CHOICES,
        help_text="'positive' if a higher value raises the predicted probability, 'negative' if it lowers it.",
    )

    def validate_importance(self, value: float) -> float:
        if not math.isfinite(value):
            raise serializers.ValidationError("Must be a finite number.")
        return value


class ModelExplanationField(serializers.Serializer):
    """Global feature importances for the model card."""

    top_features = serializers.ListField(
        child=FeatureImportanceSerializer(),
        max_length=MAX_TOP_FEATURES,
        required=False,
        default=list,
        help_text=f"At most {MAX_TOP_FEATURES} features, strongest first.",
    )
    method = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=EXPLANATION_TEXT_MAX_LENGTH,
        help_text="Short description of how the importances were computed, e.g. 'permutation importance on holdout'.",
    )
    note = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=EXPLANATION_TEXT_MAX_LENGTH,
        help_text="Optional caveat shown under the chart.",
    )

    def to_internal_value(self, data: Any) -> Any:
        # DRF drops unknown keys, so an older list key would otherwise store an empty explanation and return 200.
        if isinstance(data, dict) and "top_features" not in data:
            legacy_key = next((key for key in ("features", "feature_importances") if key in data), None)
            if legacy_key is not None:
                raise serializers.ValidationError(
                    {"top_features": [f"Send the features as 'top_features', not '{legacy_key}'."]}
                )
        return super().to_internal_value(data)

    def validate_top_features(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted((dict(f) for f in value), key=lambda f: f["importance"], reverse=True)


@extend_schema_field(
    {
        "type": "object",
        "description": (
            "Compact recipe for this iteration: feature_sql, a read-only HogQL SELECT that reads from "
            "{anchors} and returns one row per person keyed on person_id, and optional feature_transforms."
        ),
        "properties": {
            "feature_sql": {
                "type": "string",
                "description": "A read-only HogQL SELECT from {anchors}, one row per person, keyed on person_id.",
            },
            "feature_transforms": {
                "type": "array",
                "nullable": True,
                "items": {"type": "object"},
                "description": (
                    "Transforms the bundle applies to the feature columns; null or absent means none, and the "
                    "in-process path accepts none."
                ),
            },
        },
        "required": ["feature_sql"],
        "example": {
            "feature_sql": (
                "SELECT a.person_id AS distinct_id, countIf(e.event = '$pageview') AS pageviews "
                "FROM {anchors} a LEFT JOIN events e ON e.person_id = a.person_id AND e.timestamp < a.cutoff_ts "
                "GROUP BY a.person_id, a.cutoff_ts"
            ),
            "feature_transforms": [],
        },
    }
)
class IterationRecipeField(ObjectJSONField):
    pass


@extend_schema_field(
    {
        "type": "object",
        "description": (
            "Model class and hyperparameters tried this iteration. Any model_class is accepted here, "
            "because a bundle runs its own code. A run that uploads no bundle scores in process, and "
            "completion then requires an allowlisted sklearn/xgboost classifier."
        ),
        "properties": {
            "model_class": {"type": "string", "description": "Dotted path of the estimator class."},
            "model_params": {
                "type": "object",
                "nullable": True,
                "additionalProperties": True,
                "description": "Keyword arguments for the estimator's constructor; null or absent means the defaults.",
            },
        },
        "required": ["model_class"],
        "example": {"model_class": "sklearn.linear_model.LogisticRegression", "model_params": {"C": 1.0}},
    }
)
class ModelSpecField(ObjectJSONField):
    # A class name and a few hyperparameters; the recipe field holds the SQL and gets the room.
    max_bytes = MODEL_SPEC_MAX_BYTES


@extend_schema_field(
    {
        "type": "object",
        "additionalProperties": True,
        "description": "A metrics bundle keyed by metric name. Empty until the producing run records anything.",
    }
)
class MetricsBundleField(serializers.JSONField):
    pass


# ── Core serializers ------------------------------------------------------


@extend_schema_serializer(component_name="AutoresearchTrainingTrendPoint")
class TrainingTrendPointSerializer(DataclassSerializer):
    iteration_number = serializers.IntegerField(read_only=True, help_text="Iteration number inside the training run.")
    best_holdout_score = serializers.FloatField(
        read_only=True, help_text="Best holdout AUC of the run up to and including this iteration."
    )

    class Meta:
        dataclass = TrainingTrendPoint
        fields = ["iteration_number", "best_holdout_score"]


@extend_schema_serializer(component_name="AutoresearchLiveTrainingRun")
class LiveTrainingRunSerializer(DataclassSerializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique UUID of the live training run.")
    task_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text="Parent Task ID of the run's sandbox. Null for a run that an external agent opened.",
    )
    task_run_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Task run ID of the run's sandbox, which holds its log, cost and failure reason. "
            "Null for a run that an external agent opened."
        ),
    )
    task_url = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Relative URL to the run's Task detail page. Null for a run that an external agent opened.",
    )
    iteration_budget = serializers.IntegerField(read_only=True, help_text="Maximum experiments allowed for this run.")
    experiment_count = serializers.IntegerField(
        read_only=True, help_text="Experiments the agent has recorded so far in this run."
    )
    best_holdout_score = serializers.FloatField(
        read_only=True, allow_null=True, help_text="Best holdout AUC so far in this run. Null before any is recorded."
    )
    latest_agent_description = serializers.CharField(
        read_only=True, allow_blank=True, help_text="The agent's rationale for its newest experiment."
    )
    latest_summary = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Plain-language sentence on the newest experiment, for people. Null if the agent wrote none.",
    )
    trend = TrainingTrendPointSerializer(
        many=True,
        read_only=True,
        help_text=(
            "Best-so-far holdout AUC per experiment of this run, oldest first. "
            "Experiments before the first holdout score are left out."
        ),
    )

    class Meta:
        dataclass = LiveTrainingRun
        fields = [
            "id",
            "task_id",
            "task_run_id",
            "task_url",
            "iteration_budget",
            "experiment_count",
            "best_holdout_score",
            "latest_agent_description",
            "latest_summary",
            "trend",
        ]


@extend_schema_serializer(component_name="AutoresearchPredictionCoverage")
class PredictionCoverageSerializer(DataclassSerializer):
    population = serializers.IntegerField(
        read_only=True, help_text="People in the inference population at the run's cutoff."
    )
    with_score = serializers.IntegerField(
        read_only=True,
        help_text="People with a champion score inside the lookback window before the cutoff. Shadow scores do not count.",
    )
    never_scored = serializers.IntegerField(
        read_only=True,
        help_text="People with no champion score inside the lookback window. A rolling run scores these people first.",
    )
    age_days_avg = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Mean age in days of the newest score per person. Null when nobody has a score.",
    )
    age_days_p50 = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Median age in days of the newest score per person. Null when nobody has a score.",
    )
    age_days_p90 = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="90th percentile age in days of the newest score per person. Null when nobody has a score.",
    )
    age_days_max = serializers.FloatField(
        read_only=True, allow_null=True, help_text="Oldest score age in days. Null when nobody has a score."
    )
    lookback_days = serializers.IntegerField(
        read_only=True,
        help_text="How many days before the cutoff the measure reads scores. Older scores count as never scored.",
    )

    class Meta:
        dataclass = PredictionCoverage
        fields = [
            "population",
            "with_score",
            "never_scored",
            "age_days_avg",
            "age_days_p50",
            "age_days_p90",
            "age_days_max",
            "lookback_days",
        ]


@extend_schema_serializer(component_name="AutoresearchRealizedAucPoint")
class RealizedAucPointSerializer(DataclassSerializer):
    prediction_date = serializers.DateField(read_only=True, help_text="Validated prediction date.")
    realized_auc = serializers.FloatField(read_only=True, help_text="Realized AUC on that date.")

    class Meta:
        dataclass = RealizedAucPoint
        fields = ["prediction_date", "realized_auc"]


@extend_schema_serializer(component_name="AutoresearchPipeline")
# Read representation of a pipeline. Every field is declared explicitly so the generated
# AutoresearchPipeline component keeps the shape it had when this was a ModelSerializer.
class AutoresearchPipelineSerializer(DataclassSerializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique UUID of this pipeline.")
    name = serializers.CharField(max_length=255, help_text="Display name for the pipeline.")
    description = serializers.CharField(required=False, allow_blank=True, help_text="Optional free-text description.")
    target_event = serializers.CharField(
        max_length=255, help_text="PostHog event name to predict, e.g. '$pageview' or 'signed_up'."
    )
    target_definition = TargetDefinitionField(
        help_text='Resolved target definition: {"type": "event"} or {"type": "action", "action_id": N}.'
    )
    horizon_days = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
        required=False,
        help_text="Prediction horizon in days. The model predicts whether the target event occurs within this window.",
    )
    training_lookback_days = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
        required=False,
        help_text="How far back to look for training examples. Larger windows give more data but may include stale behavior.",
    )
    training_population = PopulationDefinitionField(
        help_text="Population used for training. Defines which users can appear as training examples."
    )
    inference_population = PopulationDefinitionField(
        help_text="Population scored daily. Typically broader than the training population."
    )
    cadence_days = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
        required=False,
        help_text="Re-score the inference population every N days.",
    )
    iteration_budget = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
        required=False,
        help_text="Deprecated: scheduled training no longer reads it. Use iterations_per_run.",
    )
    iteration_budget_remaining = serializers.IntegerField(
        read_only=True, help_text="Deprecated: scheduled training no longer reads or spends it."
    )
    iterations_per_run = serializers.IntegerField(
        read_only=True,
        help_text=(
            "Experiments the agent may try in each training run (1-50). Each experiment costs agent time and "
            "queries, so a higher value costs more per run. Scheduled runs and Train now use it."
        ),
    )
    research_interval_days = serializers.ChoiceField(
        choices=RESEARCH_INTERVAL_DAYS_CHOICES,
        read_only=True,
        allow_null=True,
        help_text=(
            "Days between scheduled research runs once the first burst of daily runs ends: 7, 14, 30, 60 or 90. "
            "Null means only when asked: no scheduled research, so the only training cost comes from runs you "
            "start and from rescue runs for a model that cannot score. A shorter interval costs more."
        ),
    )
    agent_model = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Model the training agent runs on, as set on this pipeline. Null uses the autoresearch default.",
    )
    agent_reasoning_effort = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Reasoning effort for the training agent, as set on this pipeline. Null uses the autoresearch default.",
    )
    effective_agent_model = serializers.CharField(
        read_only=True,
        help_text="Model the next training run uses: agent_model, or the autoresearch default when that is null.",
    )
    effective_agent_reasoning_effort = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Reasoning effort the next training run uses: agent_reasoning_effort, or the autoresearch default when "
            "that is null. Null when the model has no effort setting."
        ),
    )
    training_phase = serializers.ChoiceField(
        choices=TRAINING_PHASE_CHOICES,
        read_only=True,
        help_text=(
            "explore: a research run on each scoring day until a run does not promote a better model, or until "
            "5 research runs have run. maintain: one research run every research_interval_days."
        ),
    )
    next_research_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Start of the UTC day from which the daily sweep can start the next scheduled research run. "
            "Null when research_interval_days is null."
        ),
    )
    research_backoff_failed_runs = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text=(
            "How many research runs in a row failed, when they push next_research_at back. From the second failed "
            "run, each failure doubles the gap to the next scheduled run, up to 28 days. A completed run ends the "
            "backoff. Null when the schedule is not backing off."
        ),
    )
    research_mode = serializers.ChoiceField(
        choices=RESEARCH_MODE_CHOICES,
        read_only=True,
        help_text=(
            "What the next scheduled research run is. search: the agent's full search, on the explore and "
            "maintain schedule. refresh: a run that only refits the champion on fresh data, with 1 iteration, "
            "every research_interval_days. waiting_for_outcomes: no scheduled research until the champion has "
            "realized results. needs_attention: no scheduled research until a person looks. In every mode a live "
            "pipeline keeps scoring, and a champion that cannot score still gets a rescue run."
        ),
    )
    research_mode_source = serializers.ChoiceField(
        choices=RESEARCH_MODE_SOURCE_CHOICES,
        read_only=True,
        allow_null=True,
        help_text=(
            "Who set research_mode: agent (a training run's verdict, which the backend's evidence supported), "
            "backend (PostHog moved the pipeline back to search) or person. Null until the mode first changes."
        ),
    )
    research_mode_reason = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Why research_mode was set: the agent's verdict reason, or the backend's reason for moving back to "
            "search. Null when a person set it, or before the mode first changed."
        ),
    )
    research_mode_changed_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When research_mode last changed. Null before the mode first changed.",
    )
    not_promoted_reason = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Why the best model of the newest completed training run did not go live, for example a failed fit "
            "or a failed scorability check. Set only while the pipeline is bootstrapping with no champion."
        ),
    )
    success_auc = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Target AUC threshold. Training stops early if this score is reached.",
    )
    plateau_iterations = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
        required=False,
        help_text="Stop training if no AUC improvement is seen in this many consecutive iterations.",
    )
    output_person_property = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Person property name that stores the daily prediction score, e.g. 'predicted_p_pageview'.",
    )
    write_person_property = serializers.BooleanField(
        read_only=True,
        help_text=(
            "Whether live scoring writes the champion's score to output_person_property on each scored person. "
            "Feature flags, cohorts, workflows and insights that target people by score need it on."
        ),
    )
    status = serializers.ChoiceField(
        choices=PIPELINE_STATUS_CHOICES,
        read_only=True,
        help_text="Pipeline lifecycle status: draft, bootstrapping, running, converged, paused, or archived.",
    )
    created_by = UserBasicSerializer(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)
    last_scored_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Timestamp of the most recent completed inference run."
    )
    champion_holdout_auc = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Offline holdout AUC of the current champion model (predictive accuracy on held-out training data).",
    )
    champion_realized_auc = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Realized online AUC of the current champion model, computed from mature predictions against actual outcomes.",
    )
    champion_lift_at_10 = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Lift in the top 10% of scores for the current champion model, from its latest validated prediction date. 2.0 means the top 10% converts at twice the average rate.",
    )
    champion_is_preliminary = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text="True while the current champion model has no realized AUC yet. Null when the pipeline has no champion.",
    )
    champion_realized_auc_trend = RealizedAucPointSerializer(
        many=True,
        read_only=True,
        help_text="Realized AUC of the current champion on its newest 14 validated prediction dates, oldest first.",
    )
    champion_training_trend = TrainingTrendPointSerializer(
        many=True,
        read_only=True,
        help_text=(
            "Best-so-far holdout AUC per iteration of the training run that produced the current champion, "
            "oldest first. Iterations before the first holdout score are left out. Empty when the pipeline has no champion."
        ),
    )
    people_scored = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="People scored by the most recent completed inference run. Null before the first scoring run.",
    )
    likely_count = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text=(
            "People the newest completed live run of the current champion scored at or above likely_threshold. "
            "Null before such a run, and for runs that did not record it."
        ),
    )
    likely_threshold = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text=(
            "The Likely cut point that likely_count used, as it was when that run scored. It is the fixed "
            "cut point until enough predictions are checked. Null when likely_count is null."
        ),
    )
    first_check_expected_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=(
            "When online validation can first check the current champion against real outcomes: its earliest "
            "prediction date plus the horizon plus the ingestion grace. Null before the champion's first scoring "
            "run, and once a validation has checked it."
        ),
    )
    coverage = PredictionCoverageSerializer(
        read_only=True,
        allow_null=True,
        help_text="Score coverage and score age from the newest live champion run that measured them. Null before the first such run.",
    )
    training_run_count = serializers.IntegerField(read_only=True, help_text="Training runs started for this pipeline.")
    experiment_count = serializers.IntegerField(
        read_only=True, help_text="Experiments (iterations) recorded across every training run."
    )
    live_training_run = LiveTrainingRunSerializer(
        read_only=True,
        allow_null=True,
        help_text="Progress of the pending or running training run. Null when no run is live.",
    )

    class Meta:
        dataclass = Pipeline
        fields = [
            "id",
            "name",
            "description",
            "target_event",
            "target_definition",
            "horizon_days",
            "training_lookback_days",
            "training_population",
            "inference_population",
            "cadence_days",
            "iteration_budget",
            "iteration_budget_remaining",
            "iterations_per_run",
            "research_interval_days",
            "agent_model",
            "agent_reasoning_effort",
            "effective_agent_model",
            "effective_agent_reasoning_effort",
            "training_phase",
            "next_research_at",
            "research_backoff_failed_runs",
            "research_mode",
            "research_mode_source",
            "research_mode_reason",
            "research_mode_changed_at",
            "not_promoted_reason",
            "success_auc",
            "plateau_iterations",
            "output_person_property",
            "write_person_property",
            "status",
            "created_by",
            "created_at",
            "updated_at",
            "last_scored_at",
            "champion_holdout_auc",
            "champion_realized_auc",
            "champion_lift_at_10",
            "champion_is_preliminary",
            "champion_realized_auc_trend",
            "champion_training_trend",
            "people_scored",
            "likely_count",
            "likely_threshold",
            "first_check_expected_at",
            "coverage",
            "training_run_count",
            "experiment_count",
            "live_training_run",
        ]


@extend_schema_serializer(component_name="AutoresearchPipelineCreate")
# Create and update body for a pipeline. Validation that needs to read stored rows — the action
# target, whether a model already exists, whether the output property is taken — goes through
# the facade.
class AutoresearchPipelineCreateSerializer(DataclassSerializer):
    name = serializers.CharField(max_length=255, help_text="Display name for the pipeline.")
    description = serializers.CharField(required=False, allow_blank=True, help_text="Optional free-text description.")
    target_event = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text=(
            "PostHog event name to predict, e.g. '$pageview' or 'signed_up'. "
            "Omit when predicting an action target (pass target_definition instead)."
        ),
    )
    target_definition = TargetDefinitionField(
        required=False,
        default=dict,
        help_text=(
            'Omit (or pass {"type": "event"}) to predict target_event; pass '
            '{"type": "action", "action_id": N} to predict a PostHog action. No other shapes are accepted.'
        ),
    )
    horizon_days = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=365,
        help_text="Prediction horizon in days (1-365). The model predicts whether the target event occurs within this window.",
    )
    training_lookback_days = serializers.IntegerField(
        required=False,
        min_value=7,
        max_value=730,
        help_text="How far back to look for training examples (7-730 days). Larger windows give more data but may include stale behavior. Default: 180.",
    )
    training_population = PopulationDefinitionField(
        required=False,
        default=dict,
        help_text="Training population filter. Use {} for all identified users.",
    )
    inference_population = PopulationDefinitionField(
        required=False,
        default=dict,
        help_text="Inference population filter. Defaults to training_population if not set.",
    )
    cadence_days = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=365,
        help_text="Re-score the inference population every N days (1-365). Default: 1.",
    )
    iteration_budget = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=500,
        help_text="Deprecated: scheduled training no longer reads it. Use iterations_per_run.",
    )
    iterations_per_run = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=50,
        help_text=(
            "Experiments the agent may try in each training run (1-50). Each experiment costs agent time and "
            "queries, so a higher value costs more per run. Scheduled runs and Train now use it. Default: 5."
        ),
    )
    research_interval_days = serializers.ChoiceField(
        choices=RESEARCH_INTERVAL_DAYS_CHOICES,
        required=False,
        allow_null=True,
        help_text=(
            "Days between scheduled research runs once the first burst of daily runs ends: 7, 14, 30, 60 or 90. "
            "Null means only when asked: no scheduled research, so the only training cost comes from runs you "
            "start and from rescue runs for a model that cannot score. A shorter interval costs more. Default: 7."
        ),
    )
    agent_model = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=100,
        help_text=(
            "Model the training agent runs on, a model id from the PostHog Tasks catalogue such as "
            "'claude-opus-5-5', 'claude-sonnet-5-5' or 'gpt-6.1-sol'. Null or omitted uses the autoresearch "
            "default, Claude Opus 5.5. A larger model costs more per training run. Scheduled runs and Train now use it."
        ),
    )
    agent_reasoning_effort = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=20,
        help_text=(
            "Reasoning effort for the training agent, such as 'low', 'medium' or 'high'. It must be one the model "
            "supports, and without agent_model it is checked against the default model. Null or omitted uses the "
            "autoresearch default, medium. Higher effort costs more per training run."
        ),
    )
    research_mode = serializers.ChoiceField(
        choices=RESEARCH_MODE_CHOICES,
        required=False,
        help_text=(
            "Update only. What the next scheduled research run is: 'search' (the agent's full search, which costs "
            "a full run of iterations_per_run), 'refresh' (only refit the current model on fresh data, 1 iteration "
            "per run) or 'needs_attention' (no scheduled research until a person changes it). "
            "'waiting_for_outcomes' cannot be set by a person. A mode you set is never changed by the agent or by "
            "PostHog, except that 'search' hands the choice back to the agent's verdicts from the next run."
        ),
    )
    success_auc = serializers.FloatField(
        required=False,
        allow_null=True,
        min_value=0.0,
        max_value=1.0,
        help_text="Target AUC threshold (0-1). Training stops early if reached. Default: 0.75.",
    )
    plateau_iterations = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=INTEGER_FIELD_MAX,
        help_text="Stop training if no improvement in this many consecutive iterations (at least 1). Default: 10.",
    )
    output_person_property = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text=(
            "Person property name for the prediction score, e.g. 'predicted_p_pageview'. "
            "Auto-derived from target_event if omitted. Letters, digits, and _ $ . - only, and it cannot "
            "start with $ (reserved for PostHog's own properties); must be unique among this project's "
            "non-archived pipelines."
        ),
    )
    write_person_property = serializers.BooleanField(
        required=False,
        help_text=(
            "Write the champion's score to output_person_property on each scored person at every live scoring run. "
            "Default: false. Needed to target people by score in feature flags, cohorts, workflows and insights. "
            "Prediction events, validation and segments work without it. Turning it off, or archiving or deleting "
            "the pipeline while it is on, removes the property from the people it scored."
        ),
    )

    class Meta:
        dataclass = PipelineWrite
        fields = [
            "name",
            "description",
            "target_event",
            "target_definition",
            "horizon_days",
            "training_lookback_days",
            "training_population",
            "inference_population",
            "cadence_days",
            "iteration_budget",
            "iterations_per_run",
            "research_interval_days",
            "agent_model",
            "agent_reasoning_effort",
            "research_mode",
            "success_auc",
            "plateau_iterations",
            "output_person_property",
            "write_person_property",
        ]

    # Fields a trained model was fit against. Once any model exists they are frozen: scoring keeps
    # loading the trained artifact, so changing them would silently answer a different question.
    MODEL_DEFINING_FIELDS = api.MODEL_DEFINING_FIELDS

    @property
    def _pipeline_id(self) -> Any:
        return self.context.get("pipeline_id")

    def validate_research_mode(self, value: str) -> str:
        if self._pipeline_id is None:
            raise serializers.ValidationError("Set the research mode on an existing pipeline. A new pipeline searches.")
        if value == api.RESEARCH_MODE_NOT_SETTABLE_BY_PERSON:
            raise serializers.ValidationError(
                "Only the agent's verdict, checked against realized results, can set waiting_for_outcomes. "
                "Choose search, refresh or needs_attention."
            )
        return value

    def validate_output_person_property(self, value: str) -> str:
        if value and not _OUTPUT_PERSON_PROPERTY_RE.fullmatch(value):
            raise serializers.ValidationError(
                "Use only letters, digits, and _ $ . - characters, and do not start with $ (reserved for "
                "PostHog's own properties), e.g. 'predicted_p_signup_7d'."
            )
        return value

    @staticmethod
    def _supplied(data: Any, name: str) -> bool:
        """Whether the request body carried this field.

        ``DataclassSerializer`` leaves an unset field as the ``empty`` sentinel rather than the
        dataclass default, which is the only way to tell "absent" from "sent as the default".
        """
        return getattr(data, name, empty) is not empty

    @classmethod
    def _value(cls, data: Any, name: str, fallback: Any = None) -> Any:
        return getattr(data, name) if cls._supplied(data, name) else fallback

    def _validate_model_defining_fields_unchanged(self, team: Any, data: Any) -> None:
        pipeline_id = self._pipeline_id
        if not api.pipeline_has_models(team.pk, pipeline_id):
            return
        stored = api.get_pipeline_definition(team.pk, pipeline_id)
        changed = []
        for field_name in self.MODEL_DEFINING_FIELDS:
            if not self._supplied(data, field_name):
                continue
            current, new = getattr(stored, field_name), getattr(data, field_name)
            if field_name == "target_definition":
                # An empty stored definition and the normalized {"type": "event"} mean the same thing.
                current, new = current or {"type": "event"}, new or {"type": "event"}
            if new != current:
                changed.append(field_name)
        if changed:
            raise serializers.ValidationError(
                dict.fromkeys(
                    changed,
                    "This field cannot be changed after a model has been trained for this pipeline. "
                    "Create a new pipeline to predict a different target.",
                )
            )

    def _derive_output_person_property(self, data: Any) -> str:
        raw = self._value(data, "target_event") or "target"
        safe_name = re.sub(r"[^a-z0-9._-]+", "_", raw.lstrip("$").lower()) or "target"
        # Include the horizon so two pipelines predicting the same target over different
        # horizons don't $set the same person property and clobber each other's scores.
        horizon = self._value(data, "horizon_days") or 7
        derived = f"predicted_p_{safe_name}_{horizon}d"
        if len(derived) > OUTPUT_PERSON_PROPERTY_MAX_LENGTH:
            raise serializers.ValidationError(
                {
                    "output_person_property": (
                        "The auto-derived property name is too long for this target. "
                        "Pass output_person_property explicitly."
                    )
                }
            )
        return derived

    def _validate_agent_settings(self, team: Any, data: Any) -> None:
        if not (self._supplied(data, "agent_model") or self._supplied(data, "agent_reasoning_effort")):
            return
        # A partial update is checked as the pair it leaves stored.
        stored = api.get_pipeline_definition(team.pk, self._pipeline_id) if self._pipeline_id is not None else None
        model = self._value(data, "agent_model", stored.agent_model if stored else None)
        effort = self._value(data, "agent_reasoning_effort", stored.agent_reasoning_effort if stored else None)
        model_error = api.agent_settings_error(model, None)
        if model_error:
            raise serializers.ValidationError({"agent_model": model_error})
        effort_error = api.agent_settings_error(model, effort)
        if effort_error:
            raise serializers.ValidationError({"agent_reasoning_effort": effort_error})

    def validate(self, data: Any) -> Any:
        # DataclassSerializer hands us the constructed dataclass, not a dict, and it is frozen —
        # so derived values are collected here and applied with one `replace`.
        team = self.context["get_team"]()
        updates: dict[str, Any] = {}
        # On a partial update that doesn't touch the target, leave it untouched —
        # only resolve when creating or when a target field is actually supplied.
        is_update = self._pipeline_id is not None
        target_supplied = self._supplied(data, "target_event") or self._supplied(data, "target_definition")
        if not is_update or target_supplied:
            stored_target = (
                api.get_pipeline_definition(team.pk, self._pipeline_id).target_definition
                if self._pipeline_id is not None
                else None
            )
            target_event, target_definition = resolve_target(
                team=team,
                target_event=self._value(data, "target_event", ""),
                target_definition=self._value(data, "target_definition"),
                request=self.context.get("request"),
                stored_action_id=(stored_target or {}).get("action_id"),
            )
            updates["target_event"] = target_event
            updates["target_definition"] = target_definition
        if is_update:
            self._validate_model_defining_fields_unchanged(team, replace(data, **updates) if updates else data)
        self._validate_agent_settings(team, data)
        output_person_property = self._value(data, "output_person_property")
        if not is_update and not output_person_property:
            output_person_property = self._derive_output_person_property(replace(data, **updates) if updates else data)
            updates["output_person_property"] = output_person_property
        if is_update and (
            self._supplied(data, "output_person_property") or self._supplied(data, "write_person_property")
        ):
            stored = api.get_pipeline_definition(team.pk, self._pipeline_id)
            writes = self._value(data, "write_person_property", stored.write_person_property)
            if writes and not self._value(data, "output_person_property", stored.output_person_property):
                raise serializers.ValidationError(
                    {
                        "output_person_property": (
                            "Set a person property name before you turn on writing scores to person profiles."
                        )
                    }
                )
        if output_person_property and api.output_person_property_taken(
            team.pk, output_person_property, exclude_pipeline_id=self._pipeline_id
        ):
            raise serializers.ValidationError(
                {
                    "output_person_property": (
                        f"Another pipeline in this project already writes to '{output_person_property}'. "
                        "Choose a different output_person_property."
                    )
                }
            )
        if not is_update and not self._value(data, "inference_population"):
            updates["inference_population"] = self._value(data, "training_population", {})
        return replace(data, **updates) if updates else data


@extend_schema_serializer(component_name="AutoresearchModel")
class AutoresearchModelSerializer(DataclassSerializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique UUID of this model version.")
    pipeline = serializers.UUIDField(help_text="Pipeline this model belongs to.")
    role = serializers.ChoiceField(
        choices=MODEL_ROLE_CHOICES,
        required=False,
        help_text="Model role: 'champion' (active scoring model), 'challenger' (shadow model), or 'archived'.",
    )
    recipe_hash = serializers.CharField(
        read_only=True,
        help_text="SHA-256 of the serialized recipe. Used to deduplicate identical recipes across runs.",
    )
    model_recipe = ModelRecipeField(
        help_text="Portable recipe artifact. Feature SQL, transforms, model class, params, and metadata."
    )
    model_explanation = ModelExplanationField(
        help_text="Global feature importance and directionality. Used to explain top drivers on the model card."
    )
    holdout_score = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="AUC on the held-out test split at training time. Preliminary signal before online labels mature.",
    )
    realized_score = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Online AUC computed from actual realized outcomes. Authoritative once enough labels have matured.",
    )
    calibration_error = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Expected calibration error (ECE). Lower is better; well-calibrated models have ECE < 0.05.",
    )
    metrics = MetricsBundleField(
        required=False,
        help_text=(
            "Extended metrics bundle. Holds the holdout AUC from training, and under 'realized' the newest "
            "validated date's online metrics: realized AUC, Brier score, calibration error and bins, lift@k, "
            "average precision, confusion counts at top 10%, top 20% and Likely, base rate, and row counts."
        ),
    )
    source_training_run = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Training run that produced this model. Read that run's artifact bundle to reuse the "
            "champion's train.py and features.sql as a starting point. Null for legacy models."
        ),
    )
    agent_description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="The agent's own plain-English description of what this recipe does and why it was chosen.",
    )
    trained_on_start = serializers.DateField(
        required=False, allow_null=True, help_text="Start of the training data window (inclusive)."
    )
    trained_on_end = serializers.DateField(
        required=False, allow_null=True, help_text="End of the training data window (exclusive)."
    )
    is_preliminary = serializers.BooleanField(
        required=False,
        help_text="True if this model has not yet been validated against realized online outcomes.",
    )
    promoted_at = serializers.DateTimeField(
        required=False, allow_null=True, help_text="Timestamp when this model was promoted to champion."
    )
    archived_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="Timestamp when this model was archived (superseded or retired).",
    )
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)
    in_shadow_set = serializers.BooleanField(
        read_only=True,
        help_text=(
            "True if this model is in the pipeline's shadow set: the champion, the previous champion, "
            "and up to 3 recent fitted challengers with distinct recipes."
        ),
    )

    class Meta:
        dataclass = Model
        fields = [
            "id",
            "pipeline",
            "role",
            "recipe_hash",
            "model_recipe",
            "model_explanation",
            "holdout_score",
            "realized_score",
            "calibration_error",
            "metrics",
            "source_training_run",
            "agent_description",
            "trained_on_start",
            "trained_on_end",
            "is_preliminary",
            "promoted_at",
            "archived_at",
            "created_at",
            "updated_at",
            "in_shadow_set",
        ]


class TrainingRunSummaryLadderItemSerializer(serializers.Serializer):
    """One iteration referenced from a run summary's ladder or dead-ends list."""

    iteration_number = serializers.IntegerField(help_text="Iteration index this entry refers to.")
    holdout_score = serializers.FloatField(allow_null=True, help_text="Holdout AUC for this iteration.")
    model_class = serializers.CharField(allow_blank=True, help_text="Model class tried in this iteration.")
    agent_description = serializers.CharField(allow_blank=True, help_text="The agent's rationale for this attempt.")


class TrainingRunSummarySerializer(serializers.Serializer):
    """Tier-1 distilled summary of a completed run — the orientation memory a new run reads first."""

    target_event = serializers.CharField(help_text="Target event the run's pipeline predicts.")
    horizon_days = serializers.IntegerField(help_text="Prediction horizon, in days.")
    best_holdout_score = serializers.FloatField(allow_null=True, help_text="Best holdout AUC achieved in the run.")
    champion_promoted = serializers.BooleanField(
        help_text=(
            "Whether this run found a better model and promoted it to champion. False when the run only "
            "refreshed the champion or kept it."
        )
    )
    champion_refreshed = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Whether this run made the champion's own recipe, refit on this run's data, the new champion, "
            "because no candidate beat it by the promotion margin."
        ),
    )
    champion_model_class = serializers.CharField(allow_blank=True, help_text="Model class of the run's best model.")
    kept_ladder = TrainingRunSummaryLadderItemSerializer(
        many=True,
        help_text="Kept iterations, highest holdout AUC first — the winning approaches worth reusing.",
    )
    dead_ends = TrainingRunSummaryLadderItemSerializer(
        many=True,
        help_text="Discarded or crashed iterations — approaches already tried that did not help; avoid repeating.",
    )
    recommended_next = serializers.CharField(
        allow_blank=True, help_text="Agent's suggested next experiments for a future run. Empty if not provided."
    )
    distillation = serializers.CharField(
        allow_blank=True, help_text="Agent's 1–2 sentence distillation of what this run learned. Empty if not provided."
    )
    report_notebook_short_id = serializers.CharField(
        required=False,
        default="",
        allow_blank=True,
        help_text="Short id of the report notebook the agent built for this run. Empty if there is none.",
    )


@extend_schema_serializer(component_name="IterationTrail")
class IterationTrailSerializer(DataclassSerializer):
    """Compact, read-only view of one iteration for the cross-run history feed and the Training tab."""

    iteration_number = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
        help_text="Order of this attempt within its run (0-based).",
    )
    status = serializers.ChoiceField(
        choices=ITERATION_STATUS_CHOICES,
        help_text="Whether this recipe was kept (improved the best score), discarded, or crashed.",
    )
    holdout_score = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Holdout AUC this iteration achieved. Null if it was skipped/degenerate.",
    )
    train_score = serializers.FloatField(
        required=False, allow_null=True, help_text="Train-fold AUC for this iteration, if recorded."
    )
    agent_description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="The agent's one-line rationale for what it tried and why.",
    )
    summary = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Plain-language sentence on what this experiment tried and what happened, for people. Null if not written.",
    )
    headline = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Short title for this experiment, for people. Null if not written.",
    )
    model_spec = ModelSpecField(help_text="Model class and hyperparameters tried in this iteration.")

    class Meta:
        dataclass = IterationTrailEntry
        fields = [
            "iteration_number",
            "status",
            "holdout_score",
            "train_score",
            "agent_description",
            "summary",
            "headline",
            "model_spec",
        ]


@extend_schema_serializer(component_name="IterationTrailWithRecipe")
class IterationTrailWithRecipeSerializer(IterationTrailSerializer):
    """The trail with each iteration's recipe, for history only: a run list page would otherwise carry every recipe of every run."""

    recipe_snapshot = IterationRecipeField(
        help_text="The recipe this iteration tried: its feature_sql and transforms, so a later run can reuse them."
    )

    class Meta(IterationTrailSerializer.Meta):
        fields = [*IterationTrailSerializer.Meta.fields, "recipe_snapshot"]


@extend_schema_serializer(component_name="AutoresearchResearchEvidence")
class ResearchEvidenceSerializer(DataclassSerializer):
    """Facts the backend computed from its own rows when the run completed, to check the agent's verdict against."""

    research_runs_since_gain = serializers.IntegerField(
        help_text=(
            "Completed research runs since the last run that promoted a model that beat the champion, this run "
            "included. A run that only refreshed the champion is not a gain. Rescue runs do not count."
        )
    )
    champion_validated_dates = serializers.IntegerField(
        help_text="Prediction dates with a realized result for the champion after this run."
    )
    first_outcome_due = serializers.DateField(
        allow_null=True,
        help_text=(
            "UTC date on which the champion's first prediction date matures and can be checked against real "
            "outcomes. Null once the champion has a validated date."
        ),
    )
    consecutive_failed_runs = serializers.IntegerField(
        help_text="Failed research runs in a row just before this run. Rescue runs do not count."
    )

    class Meta:
        dataclass = ResearchEvidence
        fields = [
            "research_runs_since_gain",
            "champion_validated_dates",
            "first_outcome_due",
            "consecutive_failed_runs",
        ]


@extend_schema_serializer(component_name="AutoresearchTrainingRun")
class AutoresearchTrainingRunSerializer(DataclassSerializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique UUID of this training run.")
    pipeline = serializers.UUIDField(help_text="Pipeline this training run belongs to.")
    task_id = serializers.UUIDField(
        required=False, allow_null=True, help_text="Parent Task ID in the tasks sandbox. Null for stub runs."
    )
    task_run_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Task sandbox run ID. Null for stub/synchronous training runs.",
    )
    task_url = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Relative URL to the underlying sandbox Task detail page. Null for stub/synchronous training runs.",
    )
    status = serializers.ChoiceField(
        choices=TRAINING_RUN_STATUS_CHOICES,
        read_only=True,
        help_text="Run status: pending, running, completed, or failed.",
    )
    kickoff_reason = serializers.ChoiceField(
        choices=KICKOFF_REASON_CHOICES,
        read_only=True,
        allow_null=True,
        help_text=(
            "Why the run started: explore (the first burst of daily runs), scheduled (the research interval), "
            "refresh (the pipeline's research mode is refresh, so the run only refits the champion), rescue (the "
            "champion cannot score) or manual (a person or an agent asked). Null for older runs."
        ),
    )
    agent_runtime_adapter = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Runtime that drove the training agent, 'claude' or 'codex'. Null for older runs and runs with no task.",
    )
    agent_model = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Model the training agent ran on. Null for older runs and runs with no task.",
    )
    agent_model_label = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Display name of agent_model, e.g. 'Claude Opus 5.5'. Null when agent_model is null.",
    )
    agent_reasoning_effort = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Reasoning effort the training agent ran at. Null for older runs, runs with no task, and models with no effort setting.",
    )
    iteration_budget = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
        required=False,
        help_text="Maximum iterations allowed for this run.",
    )
    iteration_count = serializers.IntegerField(read_only=True, help_text="Number of iterations completed.")
    best_holdout_score = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Best holdout AUC achieved across all iterations in this run.",
    )
    summary = TrainingRunSummarySerializer(
        read_only=True,
        allow_null=True,
        help_text="Distilled cross-run learning summary written on completion. Null until the run completes.",
    )
    reader_summary = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="One or two plain sentences on what this run learned, for people. Null if not written.",
    )
    headline = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Short title for this run, for people. Null if not written.",
    )
    next_steps = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        allow_null=True,
        help_text="Short plain-language next steps for people, at most 5. Null if not written.",
    )
    verdict = serializers.ChoiceField(
        choices=TRAINING_RUN_VERDICT_CHOICES,
        read_only=True,
        allow_null=True,
        help_text=(
            "The training agent's advice on what the pipeline's research should do next: continue, refresh_only, "
            "wait_for_outcomes or needs_attention. Advice: completion applies it to the pipeline's research mode "
            "only when the backend's evidence supports it (see verdict_applied). Null when the agent gave none."
        ),
    )
    verdict_reason = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="The agent's short reason for its verdict. Null when the agent gave none.",
    )
    verdict_next_run_in_days = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Days until the next research run, as the agent suggested it. Advice only. Null when not given.",
    )
    verdict_applied = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Whether completion applied the verdict to the pipeline's research mode. False when the run was "
            "started by hand or by an external agent (advice only), when a person set the mode, or when the "
            "backend's evidence did not support the verdict. Null when the run has no verdict, or completed "
            "before verdicts were applied."
        ),
    )
    research_evidence = ResearchEvidenceSerializer(
        read_only=True,
        allow_null=True,
        help_text=(
            "Facts the backend computed about the pipeline's research when this run completed. Null until the run "
            "completes, and for runs completed before the evidence existed or whose evidence could not be computed."
        ),
    )
    iterations = IterationTrailSerializer(
        many=True,
        read_only=True,
        help_text="Per-iteration breakdown — every recipe the agent tried this run, kept or discarded, "
        "with its model spec, holdout/train AUC, and one-line rationale. Ordered by iteration_number.",
    )
    error = serializers.CharField(read_only=True, allow_blank=True, help_text="Error message if the run failed.")
    started_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Timestamp when the training run started."
    )
    completed_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Timestamp when the training run completed or failed."
    )
    created_at = serializers.DateTimeField(read_only=True)

    class Meta:
        dataclass = TrainingRun
        fields = [
            "id",
            "pipeline",
            "task_id",
            "task_run_id",
            "task_url",
            "status",
            "kickoff_reason",
            "agent_runtime_adapter",
            "agent_model",
            "agent_model_label",
            "agent_reasoning_effort",
            "iteration_budget",
            "iteration_count",
            "best_holdout_score",
            "summary",
            "reader_summary",
            "headline",
            "next_steps",
            "verdict",
            "verdict_reason",
            "verdict_next_run_in_days",
            "verdict_applied",
            "research_evidence",
            "iterations",
            "error",
            "started_at",
            "completed_at",
            "created_at",
        ]


@extend_schema_serializer(component_name="AutoresearchIteration")
class AutoresearchIterationSerializer(DataclassSerializer):
    id = serializers.UUIDField(read_only=True)
    pipeline = serializers.UUIDField()
    training_run = serializers.UUIDField()
    iteration_number = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
    )
    recipe_hash = serializers.CharField(max_length=64)
    recipe_snapshot = IterationRecipeField(
        help_text="Compact recipe snapshot at time of iteration. Full artifact lives in the model row."
    )
    model_spec = ModelSpecField(help_text="Model class and hyperparameters tried in this iteration.")
    train_score = serializers.FloatField(required=False, allow_null=True)
    holdout_score = serializers.FloatField(required=False, allow_null=True)
    status = serializers.ChoiceField(choices=ITERATION_STATUS_CHOICES)
    agent_description = serializers.CharField(required=False, allow_blank=True)
    summary = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Plain-language sentence on what this experiment tried and what happened, for people.",
    )
    headline = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Short title for this experiment, for people.",
    )
    agent_confidence = serializers.FloatField(
        required=False, allow_null=True, help_text="Agent's self-assessed confidence 0–1"
    )
    parent_suggestion = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="UUID of the steering suggestion this iteration was spawned from, if any.",
    )
    baseline_of_model = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="UUID of the champion whose unchanged recipe this iteration refits on the run's data, if any.",
    )
    created_at = serializers.DateTimeField(read_only=True)

    class Meta:
        dataclass = Iteration
        fields = [
            "id",
            "pipeline",
            "training_run",
            "iteration_number",
            "recipe_hash",
            "recipe_snapshot",
            "model_spec",
            "train_score",
            "holdout_score",
            "status",
            "agent_description",
            "summary",
            "headline",
            "agent_confidence",
            "parent_suggestion",
            "baseline_of_model",
            "created_at",
        ]


class TrainingRunHistoryEntrySerializer(serializers.Serializer):
    """One prior completed training run plus its full iteration trail."""

    run_id = serializers.UUIDField(help_text="UUID of the completed training run.")
    pipeline_id = serializers.UUIDField(help_text="UUID of the pipeline this run belongs to.")
    is_current_pipeline = serializers.BooleanField(
        help_text=(
            "True if this run is from the pipeline you are training; False if it is a same-target "
            "sibling pipeline on the team."
        )
    )
    target_event = serializers.CharField(help_text="Target event this run's pipeline predicts.")
    horizon_days = serializers.IntegerField(help_text="Prediction horizon (days) of this run's pipeline.")
    best_holdout_score = serializers.FloatField(
        allow_null=True, help_text="Best holdout AUC achieved across this run's iterations."
    )
    iteration_count = serializers.IntegerField(help_text="Number of iterations recorded in this run.")
    completed_at = serializers.DateTimeField(allow_null=True, help_text="When this run completed.")
    summary = TrainingRunSummarySerializer(
        allow_null=True,
        help_text="Distilled tier-1 summary of this run — read this first to orient. Null for older runs without one.",
    )
    verdict = serializers.ChoiceField(
        choices=TRAINING_RUN_VERDICT_CHOICES,
        allow_null=True,
        help_text=(
            "The verdict this run's agent gave on what research should do next: continue, refresh_only, "
            "wait_for_outcomes or needs_attention. Null when it gave none."
        ),
    )
    verdict_reason = serializers.CharField(
        allow_null=True, help_text="Why this run's agent chose its verdict. Null when it gave none."
    )
    verdict_next_run_in_days = serializers.IntegerField(
        allow_null=True,
        help_text="Days until the next research run, as this run's agent suggested it. Null when not given.",
    )
    iterations = IterationTrailWithRecipeSerializer(
        many=True,
        help_text="The iteration trail: every recipe tried, kept or discarded, with rationale and score.",
    )


class TrainingRunHistoryQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False,
        default=5,
        min_value=1,
        max_value=api.HISTORY_LIMIT_MAX,
        help_text=f"Maximum number of prior runs to return (default 5, at most {api.HISTORY_LIMIT_MAX}).",
    )


class TrainingRunHistorySerializer(serializers.Serializer):
    """Cross-run learning memory: prior runs the agent should read before iterating."""

    runs = TrainingRunHistoryEntrySerializer(
        many=True,
        help_text=(
            "Recent completed training runs — the current pipeline first, then same-target sibling "
            "pipelines on the team — newest first. Mine these to reuse winning features and avoid "
            "repeating discarded approaches."
        ),
    )


class OnlinePerformanceQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False,
        default=api.ONLINE_PERFORMANCE_DATES_DEFAULT,
        min_value=1,
        max_value=api.ONLINE_PERFORMANCE_DATES_MAX,
        help_text=(
            f"Maximum number of validated prediction dates to return, newest first "
            f"(default {api.ONLINE_PERFORMANCE_DATES_DEFAULT}, at most {api.ONLINE_PERFORMANCE_DATES_MAX}). "
            "Each date returns one row per model that emitted predictions on it."
        ),
    )


class CalibrationBinSerializer(serializers.Serializer):
    n = serializers.IntegerField(help_text="Number of scored users in this bin.")
    mean_p_y = serializers.FloatField(help_text="Mean predicted probability of the users in this bin.")
    positive_rate = serializers.FloatField(
        help_text="Fraction of the users in this bin who did the target event within the horizon."
    )


class ConfusionCountsSerializer(serializers.Serializer):
    tp = serializers.IntegerField(help_text="True positives: flagged users who did the target event.")
    fp = serializers.IntegerField(help_text="False positives: flagged users who did not do the target event.")
    fn = serializers.IntegerField(help_text="False negatives: users not flagged who did the target event.")
    tn = serializers.IntegerField(help_text="True negatives: users not flagged who did not do the target event.")
    n_flagged = serializers.IntegerField(
        help_text=(
            "Number of users the cutoff flagged (tp + fp). Top-k cutoffs flag every user tied at the "
            "boundary score, so this can be a little above k."
        )
    )
    precision = serializers.FloatField(
        allow_null=True,
        help_text="tp / n_flagged: share of flagged users who did the target event. Null when no user was flagged.",
    )
    recall = serializers.FloatField(
        allow_null=True,
        help_text=(
            "tp / (tp + fn): share of users who did the target event that the cutoff flagged. Null when no user did it."
        ),
    )


class ConfusionByCutoffSerializer(serializers.Serializer):
    top_10 = ConfusionCountsSerializer(help_text="Counts when the top 10% of users by score are flagged.")
    top_20 = ConfusionCountsSerializer(help_text="Counts when the top 20% of users by score are flagged.")
    likely = ConfusionCountsSerializer(
        help_text=("Counts when users in the Likely segment, with a score of likely_threshold or higher, are flagged.")
    )


class OnlinePerformanceRowSerializer(serializers.Serializer):
    validation_run_id = serializers.UUIDField(help_text="UUID of the validation run that recorded these metrics.")
    prediction_date = serializers.DateField(help_text="Date the predictions were made for (UTC).")
    horizon_days = serializers.IntegerField(help_text="Prediction horizon, in days, the predictions were made under.")
    weekday = serializers.IntegerField(
        help_text="ISO weekday of the prediction date: 1 is Monday and 7 is Sunday. Use it to find weekday effects."
    )
    model_id = serializers.UUIDField(help_text="UUID of the model that emitted the predictions.")
    emitted_role = serializers.CharField(
        help_text="Role the model had when it emitted the predictions: 'champion' or 'challenger'."
    )
    current_role = serializers.CharField(
        help_text=(
            "Role the model has now: 'champion', 'challenger', 'archived', or 'deleted'. "
            "A former champion that a promotion archived keeps its rows."
        )
    )
    n_scored = serializers.IntegerField(help_text="Number of users the model scored on this date.")
    n_positive = serializers.IntegerField(help_text="Number of scored users who did the target event in the horizon.")
    base_rate = serializers.FloatField(
        help_text="Fraction of scored users who did the target event (n_positive / n_scored)."
    )
    mean_p_y = serializers.FloatField(
        allow_null=True,
        help_text=(
            "Mean predicted probability. Compare it with base_rate: a higher value means the model "
            "over-predicts. Null for dates validated before this metric existed."
        ),
    )
    realized_auc = serializers.FloatField(
        allow_null=True, help_text="Realized ROC AUC against actual outcomes. Null when the date has one class only."
    )
    realized_auc_ci_low = serializers.FloatField(
        allow_null=True,
        help_text="Lower bound of the 95% AUC interval (Hanley-McNeil). Null when realized_auc is null.",
    )
    realized_auc_ci_high = serializers.FloatField(
        allow_null=True,
        help_text="Upper bound of the 95% AUC interval (Hanley-McNeil). Null when realized_auc is null.",
    )
    brier_score = serializers.FloatField(allow_null=True, help_text="Brier score. Lower is better.")
    calibration_error = serializers.FloatField(
        allow_null=True, help_text="Expected calibration error over 10 equal-width bins. Lower is better."
    )
    lift_at_10 = serializers.FloatField(
        allow_null=True, help_text="Positives in the top 10% by score, relative to a random 10%."
    )
    lift_at_20 = serializers.FloatField(
        allow_null=True, help_text="Positives in the top 20% by score, relative to a random 20%."
    )
    average_precision = serializers.FloatField(
        allow_null=True,
        help_text=(
            "Average precision: area under the precision-recall curve. Higher is better, and a random model "
            "scores about base_rate. Null when no scored user did the target event, or for dates validated "
            "before this metric existed."
        ),
    )
    confusion = ConfusionByCutoffSerializer(
        allow_null=True,
        help_text=(
            "Confusion counts, precision and recall at three cutoffs: top 10%, top 20%, and the Likely segment. "
            "Null for dates validated before this metric existed."
        ),
    )
    likely_threshold = serializers.FloatField(
        allow_null=True,
        help_text=(
            "The Likely cut point the 'likely' confusion counts used for this date, from the base rate of the "
            "dates checked before it. Null when confusion is null."
        ),
    )
    calibration_bins = CalibrationBinSerializer(
        many=True,
        allow_null=True,
        help_text=(
            "Calibration table with up to 10 bins cut at score quantiles, lowest scores first. "
            "Users with equal scores share a bin, so heavy ties give fewer bins. "
            "Null for dates validated before this metric existed."
        ),
    )
    warning = serializers.CharField(
        allow_null=True,
        help_text="'single_class_no_auc' when every scored user had the same outcome, otherwise null.",
    )
    validated_at = serializers.DateTimeField(allow_null=True, help_text="When the validation run completed.")


class PredictionSegmentThresholdsSerializer(serializers.Serializer):
    likely_threshold = serializers.FloatField(
        help_text=(
            "Users with a score at or above this probability are in the Likely segment: likely_lift times the "
            "base rate, capped halfway between the base rate and 1. A fixed cut point when base_rate_source is fixed."
        )
    )
    possible_threshold = serializers.FloatField(
        help_text=(
            "Users with a score at or above this probability and below likely_threshold are in the Possible "
            "segment, and users below it are Unlikely. Equal to base_rate, or a fixed cut point when base_rate_source is fixed."
        )
    )
    likely_lift = serializers.FloatField(
        help_text="How many times the base rate a score must reach to be in the Likely segment."
    )
    base_rate = serializers.FloatField(
        allow_null=True,
        help_text=(
            "The base rate the cut points use. When base_rate_source is realized, the fraction of the champion's scored "
            "users who did the target event, pooled over the newest checked dates. When base_rate_source is training, the "
            "fraction of the champion's training population that did it. Null when base_rate_source is fixed."
        ),
    )
    base_rate_dates = serializers.IntegerField(help_text="Number of checked prediction dates the base rate pools.")
    base_rate_source = serializers.ChoiceField(
        choices=BASE_RATE_SOURCE_CHOICES,
        help_text=(
            "Where the cut points come from. realized: the checked dates hold enough positives. training: no "
            "realized base rate yet, so the champion's training population sets it. fixed: neither is available, "
            "so fixed cut points apply."
        ),
    )
    champion_mean_p_y = serializers.FloatField(
        allow_null=True,
        help_text=(
            "The current champion's mean predicted probability over the checked dates it scored as champion. "
            "Null until those dates hold enough positives."
        ),
    )
    champion_base_rate = serializers.FloatField(
        allow_null=True,
        help_text="The real rate of the target event over the same dates as champion_mean_p_y.",
    )
    scores_miscalibrated = serializers.BooleanField(
        help_text=(
            "True when champion_mean_p_y is far above or below champion_base_rate. The scores "
            "are then not probabilities (for example after class weighting in train.py), so a score of likely_lift "
            "times the base rate does not mean the user is that many times as likely to convert."
        )
    )


class OnlinePerformanceSerializer(serializers.Serializer):
    rows = OnlinePerformanceRowSerializer(
        many=True,
        help_text=(
            "One row per model per validated prediction date, newest date first. "
            "Empty until a prediction horizon has elapsed and online validation has run."
        ),
    )
    segment_thresholds = PredictionSegmentThresholdsSerializer(
        help_text=(
            "The current cut points between the Likely, Possible and Unlikely segments, set by lift over the "
            "realized base rate. They do not depend on limit."
        )
    )


@extend_schema_serializer(component_name="AutoresearchRun")
class AutoresearchRunSerializer(DataclassSerializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique UUID of this run.")
    pipeline = serializers.UUIDField(help_text="Pipeline this run belongs to.")
    model = serializers.UUIDField(
        required=False, allow_null=True, help_text="Model used for scoring. Null for validation runs."
    )
    run_type = serializers.ChoiceField(
        choices=RUN_TYPE_CHOICES,
        help_text="Type of run: 'inference' (daily scoring) or 'validation' (outcome evaluation).",
    )
    status = serializers.ChoiceField(
        choices=RUN_STATUS_CHOICES,
        required=False,
        help_text="Run status: pending, running, completed, or failed.",
    )
    rows_scored = serializers.IntegerField(
        min_value=INTEGER_FIELD_MIN,
        max_value=INTEGER_FIELD_MAX,
        required=False,
        allow_null=True,
        help_text="Number of users scored in this inference run.",
    )
    metrics = MetricsBundleField(
        help_text=(
            "Run metrics: score distribution summary, validation AUC, etc. An inference run records "
            "'rows_eligible', the users in the inference population. When it is larger than rows_scored, the run "
            "scored a rolling part of the population: users never scored first, then users whose last score was oldest."
        )
    )
    coverage = PredictionCoverageSerializer(
        read_only=True,
        allow_null=True,
        help_text="Score coverage and score age at the cutoff of a live champion run. Null for backfill, shadow, validation and older runs.",
    )
    error = serializers.CharField(required=False, allow_blank=True, help_text="Error message if the run failed.")
    started_at = serializers.DateTimeField(required=False, allow_null=True, help_text="Timestamp when the run started.")
    completed_at = serializers.DateTimeField(
        required=False, allow_null=True, help_text="Timestamp when the run completed or failed."
    )
    created_at = serializers.DateTimeField(read_only=True)

    class Meta:
        dataclass = Run
        fields = [
            "id",
            "pipeline",
            "model",
            "run_type",
            "status",
            "rows_scored",
            "metrics",
            "coverage",
            "error",
            "started_at",
            "completed_at",
            "created_at",
        ]


# ── Validation serializers -------------------------------------------------


class ValidationWarningSerializer(serializers.Serializer):
    # A CharField on purpose: a ChoiceField named `code` collides with another product's `code` enum in drf-spectacular.
    code = serializers.CharField(
        help_text=(
            "Machine-readable warning code. 'horizon_exceeds_lookback', and 'population_too_large' with severity "
            "'error', mean a run would fail: fix the definition before creating. 'population_too_large' with "
            "severity 'info' means training uses a sample of the population, or each scoring run scores a rolling "
            "part of it: users never scored first, then users whose last score was oldest. 'low_volume', "
            "'low_positives' and "
            "'low_negatives' mean the data is too thin for a reliable model (severity 'error', advisory). "
            "'moderate_volume', 'mostly_anonymous_population', 'extreme_imbalance' and 'near_universal' are "
            "severity 'warning'."
        ),
    )
    message = serializers.CharField(help_text="Human-readable warning description.")
    severity = serializers.ChoiceField(
        choices=["info", "warning", "error"],
        help_text=(
            "Severity level. 'error' means training would fail or the data is too thin for a reliable model; "
            "see 'code' for which. 'warning' is worth acknowledging. Creation enforces none of them."
        ),
    )


class ValidatePipelineRequestSerializer(serializers.Serializer):
    target_event = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text=(
            "Event name to predict, e.g. '$pageview'. Must exist in the team's event schema. "
            "Omit when predicting an action target (pass target_definition instead)."
        ),
    )
    target_definition = TargetDefinitionField(
        required=False,
        default=dict,
        help_text=(
            'Optional target definition. Pass {"type": "action", "action_id": N} to predict a '
            "PostHog action (multi-step / property / autocapture matcher) instead of a single event."
        ),
    )
    horizon_days = serializers.IntegerField(
        default=7,
        min_value=1,
        max_value=365,
        help_text="Predict whether the target event occurs within this many days.",
    )
    training_lookback_days = serializers.IntegerField(
        default=180,
        min_value=7,
        max_value=730,
        help_text="How far back to look for training examples. Default: 180.",
    )
    training_population = PopulationDefinitionField(
        default=dict,
        help_text="Population filter for training examples. Use {} for all identified users.",
    )
    inference_population = PopulationDefinitionField(
        default=dict,
        help_text=(
            "Population filter for daily scoring. When omitted or empty, the training population is "
            "counted, as creation stores it."
        ),
    )


class ValidatePipelineResponseSerializer(serializers.Serializer):
    can_proceed = serializers.BooleanField(
        help_text=(
            "False when any warning has severity 'error'. Creation does not enforce it, but a definition with "
            "an 'error' 'population_too_large' or 'horizon_exceeds_lookback' cannot train."
        )
    )
    requires_acknowledgement = serializers.BooleanField(
        help_text="True if there are non-blocking warnings the user should acknowledge before proceeding."
    )
    estimated_training_rows = serializers.IntegerField(
        allow_null=True,
        help_text="Estimated number of user-level training rows based on the population and lookback window.",
    )
    positive_count = serializers.IntegerField(
        allow_null=True,
        help_text="Estimated number of positive examples (users who performed the target event).",
    )
    negative_count = serializers.IntegerField(allow_null=True, help_text="Estimated number of negative examples.")
    base_rate = serializers.FloatField(
        allow_null=True,
        help_text="Fraction of the training population that performed the target event.",
    )
    inference_population_size = serializers.IntegerField(
        allow_null=True,
        help_text="Estimated number of users in the inference (daily scoring) population.",
    )
    warnings = ValidationWarningSerializer(
        many=True, help_text="List of validation warnings. Check 'severity' and 'code'."
    )
    error = serializers.CharField(
        allow_null=True,
        help_text=(
            "Why validation did not run, or null when it did. A query error in the definition itself "
            "is passed through; any other failure is a generic message and the detail is logged."
        ),
    )
    error_code = serializers.ChoiceField(
        choices=VALIDATION_ERROR_CODE_CHOICES,
        allow_null=True,
        help_text=(
            "Why validation did not run, or null when it did. 'invalid_definition': a query error in the "
            "definition, so fix it before retrying. 'too_expensive': the counts ran out of time or memory on this "
            "project's data, so a retry fails the same way; narrow the population, for example to people who "
            "performed a specific event, or shorten training_lookback_days. 'unavailable': anything else, worth "
            "a retry."
        ),
    )


class StartTrainingRequestSerializer(serializers.Serializer):
    iteration_budget = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=50,
        help_text=(
            "Iterations for this training run. Defaults to the pipeline's iterations_per_run. "
            "The project's iteration limit per run can lower it."
        ),
    )


class TrainingRunCapReachedSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Why the run did not start.")
    used = serializers.IntegerField(
        help_text="Sandbox training runs the project started that count against its daily limit, across all its pipelines."
    )
    limit = serializers.IntegerField(help_text="The project's daily limit of sandbox training runs.")
    next_slot_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the next training run can start. Null when training runs are turned off for the project.",
    )


class TrainingBudgetReachedSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Why the run did not start.")
    code = serializers.CharField(
        help_text="Always 'training_budget_reached'. Tells this refusal apart from the daily limit, which has no code."
    )
    spent_usd = serializers.FloatField(
        help_text=(
            "Token and compute cost, in US dollars, of the project's sandbox training runs created this UTC calendar "
            "month, across all its pipelines. A run whose cost is not recorded yet counts as 0."
        )
    )
    limit_usd = serializers.IntegerField(
        help_text="The project's monthly training budget, in whole US dollars. 0 means training is turned off."
    )
    resets_at = serializers.DateTimeField(help_text="When the budget resets: the start of the next UTC calendar month.")


START_TRAINING_REFUSED_SERIALIZER = PolymorphicProxySerializer(
    component_name="StartTrainingRefused",
    serializers=[TrainingRunCapReachedSerializer, TrainingBudgetReachedSerializer],
    resource_type_field_name=None,
)


def _limit_source_field(limit: str) -> serializers.ChoiceField:
    return serializers.ChoiceField(
        choices=LIMIT_SOURCE_CHOICES,
        help_text=(
            f"Where {limit} comes from. project: an override for this project. default: the fleet-wide default. "
            "code: the built-in default, because no override is set or no override was readable. "
            "project_setting: the training spend cap this project chose, below the staff ceiling."
        ),
    )


class ProjectLimitsSerializer(DataclassSerializer):
    max_training_runs_per_day = serializers.IntegerField(
        help_text="The project's daily limit of sandbox training runs, across all its pipelines. 0 means training is turned off."
    )
    training_runs_used = serializers.IntegerField(
        help_text="Sandbox training runs the project started that count against its daily limit, across all its pipelines."
    )
    next_slot_at = serializers.DateTimeField(
        allow_null=True,
        help_text=(
            "When the next training run can start, while the project is at its daily limit. "
            "Null while a run can start now, and when training is turned off."
        ),
    )
    max_iterations_per_run = serializers.IntegerField(
        help_text="Most experiments any one training run gets. A pipeline's iterations_per_run above this is lowered to it."
    )
    max_live_pipelines = serializers.IntegerField(
        help_text=(
            "Most pipelines the project may have live (bootstrapping, running or converged, or a draft with an open "
            "training run, which goes live when the run promotes). Starting a draft's first training run or "
            "resuming a paused pipeline is refused at this limit."
        )
    )
    live_pipelines = serializers.IntegerField(
        help_text=("Pipelines that count against max_live_pipelines now. Can exceed it if the limit was lowered.")
    )
    max_training_spend_usd_per_month = serializers.IntegerField(
        help_text=(
            "The project's monthly training budget, in whole US dollars. A training run is refused once "
            "training_spend_usd reaches it. A run in progress is never stopped. 0 means training is turned off."
        )
    )
    training_spend_ceiling_usd_per_month = serializers.IntegerField(
        help_text=(
            "The most the project can set max_training_spend_usd_per_month to, in whole US dollars. "
            "Only staff can change it."
        )
    )
    training_spend_usd = serializers.FloatField(
        help_text=(
            "Token and compute cost, in US dollars, of the project's sandbox training runs created this UTC calendar "
            "month, a run in progress included. A run whose cost is not recorded yet counts as 0."
        )
    )
    training_spend_resets_at = serializers.DateTimeField(
        help_text="When training_spend_usd resets to 0: the start of the next UTC calendar month."
    )
    max_training_runs_per_day_source = _limit_source_field("max_training_runs_per_day")
    max_iterations_per_run_source = _limit_source_field("max_iterations_per_run")
    max_live_pipelines_source = _limit_source_field("max_live_pipelines")
    max_training_spend_usd_per_month_source = _limit_source_field("max_training_spend_usd_per_month")

    class Meta:
        dataclass = ProjectLimits
        fields = [
            "max_training_runs_per_day",
            "training_runs_used",
            "next_slot_at",
            "max_iterations_per_run",
            "max_live_pipelines",
            "live_pipelines",
            "max_training_spend_usd_per_month",
            "training_spend_ceiling_usd_per_month",
            "training_spend_usd",
            "training_spend_resets_at",
            "max_training_runs_per_day_source",
            "max_iterations_per_run_source",
            "max_live_pipelines_source",
            "max_training_spend_usd_per_month_source",
        ]


class ProjectLimitsUpdateSerializer(serializers.Serializer):
    max_training_spend_usd_per_month = serializers.IntegerField(
        min_value=0,
        allow_null=True,
        help_text=(
            "The project's own monthly training budget, in whole US dollars. It covers sandbox training runs only: "
            "at the budget a new training run is refused, a run in progress finishes, and scoring continues. "
            "Must be at most training_spend_ceiling_usd_per_month. 0 turns training off. "
            "Null clears the project's budget, so the ceiling applies."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # The other limits are staff-only, so naming one is refused rather than silently ignored.
        staff_only = sorted(set(self.initial_data) - set(self.fields))
        if staff_only:
            raise serializers.ValidationError(
                dict.fromkeys(staff_only, "Only staff can change this limit. Contact support to change it.")
            )
        return attrs


# ── Agent-recorded training serializers ────────────────────────────────────


class OpenTrainingRunSerializer(serializers.Serializer):
    """Input for opening an agent-driven training run."""

    iteration_budget = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=500,
        help_text="Iteration budget for this run. Defaults to the pipeline's iterations_per_run if omitted.",
    )


class RecordIterationSerializer(serializers.Serializer):
    """Input for recording one training iteration. Validated against the recipe allowlist."""

    iteration_number = serializers.IntegerField(
        min_value=0,
        max_value=INTEGER_FIELD_MAX,
        help_text="Zero-based index of this iteration within the run. Re-sending the same number updates that iteration (idempotent).",
    )
    recipe_snapshot = IterationRecipeField(
        help_text="Compact recipe for this iteration: feature_sql (HogQL SELECT keyed on person_id) and transforms.",
    )
    model_spec = ModelSpecField(
        help_text=(
            "model_class and model_params tried this iteration. Any class is accepted here; the sklearn/xgboost "
            "allowlist applies at completion, to a run that uploaded no bundle."
        ),
    )
    status = serializers.ChoiceField(
        choices=["kept", "discarded", "crashed"],
        help_text="'kept' if this iteration improved on the best score, 'discarded' otherwise, 'crashed' on failure.",
    )
    train_score = FiniteFloatField(
        required=False,
        allow_null=True,
        min_value=0,
        max_value=1,
        help_text="Training-set AUC for this iteration (0-1).",
    )
    holdout_score = FiniteFloatField(
        required=False,
        allow_null=True,
        min_value=0,
        max_value=1,
        help_text="Held-out AUC for this iteration (0-1). Used to pick the champion at completion.",
    )
    agent_description = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=AGENT_DESCRIPTION_MAX_LENGTH,
        help_text=f"Agent's plain-English rationale for this iteration. Max {AGENT_DESCRIPTION_MAX_LENGTH} characters.",
    )
    summary = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=ITERATION_SUMMARY_MAX_LENGTH,
        help_text=(
            "One plain sentence for people on what this experiment tried and what happened. "
            f"Max {ITERATION_SUMMARY_MAX_LENGTH} characters."
        ),
    )
    headline = HeadlineField(
        help_text=(
            f"A short title for people, at most {HEADLINE_MAX_LENGTH} characters, on what this experiment tried. "
            "Use plain words, with no column names, SQL or model jargon. Longer text is cut, not rejected."
        ),
    )
    agent_confidence = FiniteFloatField(
        required=False,
        allow_null=True,
        min_value=0,
        max_value=1,
        help_text="Agent's self-assessed confidence (0-1) that this iteration helps.",
    )
    parent_suggestion = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "UUID of the steering suggestion this iteration was spawned from, if any. Set it whenever the "
            "iteration acts on a pending suggestion — it links the iteration back to the suggestion for "
            "attribution and advances the suggestion to 'acted_on'."
        ),
    )
    baseline_of_model = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "UUID of the current champion when this iteration refits the champion's recipe, unchanged, on this "
            "run's materialization. Completion compares every other iteration with this iteration's holdout_score "
            "instead of the champion's stored score. Only the current champion is accepted, and only one "
            "iteration per run. Omit it on every other iteration."
        ),
    )

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            api.validate_iteration_recipe(
                model_spec=data.get("model_spec") or {}, recipe_snapshot=data.get("recipe_snapshot") or {}
            )
        except AutoresearchConflict as e:
            raise serializers.ValidationError(str(e)) from e
        return data


class RespondToSuggestionSerializer(serializers.Serializer):
    """Input for the agent to record how it interpreted a steering suggestion."""

    status = serializers.ChoiceField(
        choices=["picked_up", "acted_on", "dismissed"],
        help_text=(
            "How the agent handled the suggestion: 'picked_up' (applied as a search constraint), "
            "'acted_on' (spawned one or more iterations), or 'dismissed' (rejected — explain why in agent_response)."
        ),
    )
    agent_response = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=2000,
        help_text=(
            "Plain-English note on how the suggestion was interpreted and acted upon. A dismissal needs a "
            "note, sent now or recorded earlier. Omit it to keep the note already recorded; send an empty "
            "string to clear it."
        ),
    )


class CompleteTrainingRunSerializer(serializers.Serializer):
    """Input for finalizing a training run. The backend selects/promotes the champion."""

    best_iteration_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text=(
            "Advisory nomination. The server promotes the kept iteration with the highest holdout_score; "
            "this id only breaks a tie at that score, and a lower-scoring nomination is logged and ignored."
        ),
    )
    model_explanation = ModelExplanationField(
        required=False,
        default=dict,
        help_text="Global feature importance / directionality bundle for the champion model card.",
    )
    recommended_next = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=2000,
        help_text=(
            "What a future run should try next, given what this run learned. Stored in the run summary so the "
            "next run reads it during orientation. Keep it short and concrete; max 2000 characters."
        ),
    )
    distillation = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=2000,
        help_text=(
            "A 1–2 sentence distillation of what this run learned — the winning signal, the key transform, the "
            "dead-ends. Stored in the run summary as the cheapest thing the next run reads. Max 2000 characters."
        ),
    )
    reader_summary = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=RUN_READER_SUMMARY_MAX_LENGTH,
        help_text=(
            "One or two plain sentences for people on what this run learned. "
            f"Max {RUN_READER_SUMMARY_MAX_LENGTH} characters."
        ),
    )
    headline = HeadlineField(
        help_text=(
            f"A short title for people, at most {HEADLINE_MAX_LENGTH} characters, on what this run learned. "
            "Use plain words, with no column names, SQL or model jargon. Longer text is cut, not rejected."
        ),
    )
    next_steps = serializers.ListField(
        child=serializers.CharField(max_length=NEXT_STEP_MAX_LENGTH),
        required=False,
        allow_null=True,
        max_length=NEXT_STEPS_MAX_ITEMS,
        help_text=(
            f"Short next steps for people, at most {NEXT_STEPS_MAX_ITEMS} items of a few words each "
            f"(max {NEXT_STEP_MAX_LENGTH} characters per item)."
        ),
    )
    report_notebook_short_id = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text=(
            "Short id of the report notebook you built for this run. Stored in the run summary only if the "
            "notebook exists in this project; an unknown id is dropped and does not fail the completion."
        ),
    )
    verdict = VerdictField(
        help_text=(
            "Your advice on what this pipeline's research should do next: 'continue' (the search still finds "
            "gains or has more to try), 'refresh_only' (the search is finished; keep the model fresh with "
            "retrains), 'wait_for_outcomes' (nothing more can be learned until realized results arrive) or "
            "'needs_attention' (the data or the definition has a problem that training cannot fix). The backend "
            "checks it against its own data and sets the pipeline's research mode only when the data supports it, "
            "and never on a run started by hand or by an external agent. An unknown value is dropped and does not "
            "fail the completion."
        ),
    )
    verdict_reason = VerdictReasonField(
        help_text=(
            f"One or two plain sentences on why you chose the verdict, at most {VERDICT_REASON_MAX_LENGTH} "
            "characters. Longer text is cut, not rejected. Ignored without a verdict."
        ),
    )
    verdict_next_run_in_days = VerdictNextRunInDaysField(
        help_text=(
            "Optional: in how many days the next research run is worth starting. A suggestion the backend "
            f"clamps; a value below 1 is dropped and one above {VERDICT_NEXT_RUN_IN_DAYS_MAX} is cut. "
            "Ignored without a verdict."
        ),
    )


# ── Feature materialization serializers ─────────────────────────────────────


class MaterializeFeaturesRequestSerializer(serializers.Serializer):
    """Input for materializing the labeled training feature matrix into the run's sandbox."""

    features_sql = serializers.CharField(
        help_text=(
            "Your HogQL feature query, using the {anchors}/{lookback_days} contract. Must be a read-only "
            "SELECT keyed on person_id (aliased to distinct_id), one row per user. The backend runs it "
            "server-side against the labeled training population — no 500-row cap — and writes the resulting "
            "train/holdout feature and label parquet files into your sandbox."
        ),
    )


class MaterializeFeaturesResponseSerializer(serializers.Serializer):
    """The local sandbox paths and shape of the materialized training matrix."""

    train_features_path = serializers.CharField(
        help_text="Sandbox path to the training feature matrix parquet (distinct_id + numeric feature columns)."
    )
    train_labels_path = serializers.CharField(
        help_text="Sandbox path to the training labels parquet (distinct_id + __label)."
    )
    holdout_features_path = serializers.CharField(
        help_text="Sandbox path to the holdout feature matrix parquet (same columns as train_features)."
    )
    holdout_labels_path = serializers.CharField(
        help_text="Sandbox path to the holdout labels parquet (distinct_id + __label)."
    )
    n_train = serializers.IntegerField(help_text="Number of rows in the training split.")
    n_holdout = serializers.IntegerField(help_text="Number of rows in the holdout split.")
    n_features = serializers.IntegerField(help_text="Number of numeric feature columns produced by features_sql.")
    feature_cols = serializers.ListField(
        child=serializers.CharField(),
        help_text="The numeric feature column names (excludes distinct_id, __label, __fold).",
    )
    elapsed_s = serializers.FloatField(
        help_text=(
            "Seconds the server spent on the queries that materialized the matrix. Scoring runs features_sql "
            "over the whole inference population on every cadence, so a slow query here is slow there too."
        )
    )
    rows_read = serializers.IntegerField(help_text="Rows ClickHouse read to materialize the matrix.")
    hints = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Advice on the cost of features_sql. A hint does not block the materialization or the upload, "
            "but a champion whose features.sql cannot score today's population in time is not promoted."
        ),
    )


# ── Artifact bundle serializers ─────────────────────────────────────────────


class ArtifactUploadSerializer(serializers.Serializer):
    """Input for uploading one file of a training run's artifact bundle."""

    path = serializers.CharField(
        max_length=500,
        help_text=(
            "Relative path within the bundle, e.g. 'train.py', 'predict.py', 'features.sql', "
            "or 'eda/iter-3-gbm.ipynb'. Segments are limited to [A-Za-z0-9_.-]; "
            "absolute paths and '..' traversal are rejected."
        ),
    )
    content_base64 = serializers.CharField(
        help_text=(
            "File contents, base64-encoded. Decoded server-side and written to object storage. Max 10 MB decoded."
        ),
    )


class ArtifactPathSerializer(serializers.Serializer):
    """Input for fetching or deleting one bundle file by path."""

    path = serializers.CharField(
        max_length=500,
        help_text="Relative path of the file within the bundle, e.g. 'train.py'.",
    )


class StoredArtifactSerializer(serializers.Serializer):
    """Result of an upload: where the file landed and its content hash."""

    path = serializers.CharField(help_text="Relative path the file was stored at.")
    size_bytes = serializers.IntegerField(help_text="Decoded file size in bytes.")
    sha256 = serializers.CharField(help_text="SHA-256 hex digest of the decoded file content.")


class ArtifactContentSerializer(serializers.Serializer):
    """A single bundle file's content, base64-encoded."""

    path = serializers.CharField(help_text="Relative path of the file within the bundle.")
    size_bytes = serializers.IntegerField(help_text="File size in bytes.")
    sha256 = serializers.CharField(help_text="SHA-256 hex digest of the file content.")
    content_base64 = serializers.CharField(help_text="File contents, base64-encoded.")


class ArtifactListSerializer(serializers.Serializer):
    """The relative paths present in a training run's bundle."""

    paths = serializers.ListField(
        child=serializers.CharField(),
        help_text="Relative paths of every file stored under this training run's bundle prefix.",
    )
    count = serializers.IntegerField(help_text="Number of files in the bundle.")


class ArtifactDeleteResultSerializer(serializers.Serializer):
    """Whether a delete removed an existing file."""

    path = serializers.CharField(help_text="Relative path targeted for deletion.")
    deleted = serializers.BooleanField(help_text="True if a file existed and was removed; False if nothing was there.")


# ── Suggestion serializers ─────────────────────────────────────────────────


@extend_schema_serializer(component_name="AutoresearchSuggestion")
class AutoresearchSuggestionSerializer(DataclassSerializer):
    id = serializers.UUIDField(read_only=True, help_text="Unique UUID of this suggestion.")
    pipeline = serializers.UUIDField(help_text="Pipeline this suggestion targets.")
    prompt = serializers.CharField(help_text="Free-text hypothesis or direction for the agent to explore.")
    priority = serializers.ChoiceField(
        choices=SUGGESTION_PRIORITY_CHOICES,
        required=False,
        help_text="'try_next' instructs the agent to act on this before other iterations; 'consider' is advisory.",
    )
    status = serializers.ChoiceField(
        choices=SUGGESTION_STATUS_CHOICES,
        read_only=True,
        help_text="Lifecycle status: 'queued' (awaiting pickup), 'picked_up' (agent is applying as a constraint), 'acted_on' (agent spawned iterations), 'dismissed' (agent rejected with rationale).",
    )
    # Named `source` to keep the field the API already exposes; it shadows DRF's own
    # Field.source attribute, which is a typing conflict only.
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=SUGGESTION_SOURCE_CHOICES,
        read_only=True,
        help_text="'user' for human-submitted suggestions; 'agent' for agent-generated hypotheses.",
    )
    agent_response = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="Agent's note on how the suggestion was interpreted and acted upon. Populated after pickup.",
    )
    created_by = UserBasicSerializer(
        read_only=True, allow_null=True, help_text="The user who submitted it; null for an agent-authored suggestion."
    )
    linked_iteration_ids = serializers.ListField(
        child=serializers.UUIDField(),
        read_only=True,
        help_text="UUIDs of iterations spawned from this suggestion.",
    )
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)

    class Meta:
        dataclass = Suggestion
        fields = [
            "id",
            "pipeline",
            "prompt",
            "priority",
            "status",
            "source",
            "agent_response",
            "created_by",
            "linked_iteration_ids",
            "created_at",
            "updated_at",
        ]


class CreateSuggestionSerializer(serializers.Serializer):
    prompt = serializers.CharField(
        max_length=2000,
        help_text="Free-text hypothesis or direction for the agent to explore, e.g. 'try a tree-based model' or 'remove recency features, I suspect leakage'.",
    )
    priority = serializers.ChoiceField(
        choices=["try_next", "consider"],
        default="consider",
        help_text="'try_next' asks the agent to act on this before other autonomous iterations; 'consider' is advisory context.",
    )


# ── Training agent model serializers ──────────────────────────────────────────


class AgentReasoningEffortOptionSerializer(DataclassSerializer):
    value = serializers.CharField(help_text="Effort id to pass as agent_reasoning_effort, e.g. 'medium'.")
    label = serializers.CharField(help_text="Display name, e.g. 'Medium'.")  # type: ignore[assignment]

    class Meta:
        dataclass = AgentReasoningEffortOption
        fields = ["value", "label"]


class AgentModelOptionSerializer(DataclassSerializer):
    model = serializers.CharField(help_text="Model id to pass as agent_model, e.g. 'claude-sonnet-5-5'.")
    label = serializers.CharField(help_text="Display name, e.g. 'Claude Sonnet 5.5'.")  # type: ignore[assignment]
    runtime_adapter = serializers.CharField(help_text="Runtime that drives the model: 'claude' or 'codex'.")
    supported_efforts = AgentReasoningEffortOptionSerializer(
        many=True, help_text="Reasoning efforts this model supports. Empty when it has no effort setting."
    )
    cost_multiplier = serializers.CharField(
        allow_null=True,
        help_text="Token price relative to Claude Sonnet 5, e.g. '2×'. Null when no rate is known.",
    )

    class Meta:
        dataclass = AgentModelOption
        fields = ["model", "label", "runtime_adapter", "supported_efforts", "cost_multiplier"]


class AgentModelOptionsSerializer(DataclassSerializer):
    default_model = serializers.CharField(help_text="Model a pipeline with a null agent_model trains on.")
    default_model_label = serializers.CharField(help_text="Display name of default_model.")
    default_reasoning_effort = serializers.CharField(
        allow_null=True, help_text="Reasoning effort a pipeline with a null agent_reasoning_effort trains at."
    )
    models = AgentModelOptionSerializer(many=True, help_text="Models a pipeline may set as agent_model.")

    class Meta:
        dataclass = AgentModelOptions
        fields = ["default_model", "default_model_label", "default_reasoning_effort", "models"]


# ── Template serializers ───────────────────────────────────────────────────────


class TemplateInfoSerializer(serializers.Serializer):
    key = serializers.ChoiceField(
        choices=TEMPLATE_KEY_CHOICES,
        help_text="Template identifier, e.g. 'likely_active_soon'. Pass to autoresearch-resolve-template-create.",
    )
    display_name = serializers.CharField(help_text="Human-readable template name.")
    description = serializers.CharField(help_text="What this template predicts and who it is for.")
    default_horizon_days = serializers.IntegerField(
        help_text="Default prediction horizon in days. Can be overridden when resolving.",
    )
    requires_user_event = serializers.BooleanField(
        help_text=(
            "If true, you must supply a target_event when resolving — the template does not auto-select one. "
            "Required for 'feature_adoption' and 'repeat_key_behavior'."
        ),
    )
    requires_activity_resolution = serializers.BooleanField(
        help_text=(
            "If true, the target event is automatically resolved from your event schema "
            "($pageview, $screen, or the highest-volume non-noisy event). "
            "You can override the resolved event when resolving the template."
        ),
    )
    notes = serializers.CharField(help_text="Usage guidance and implementation notes.")


@extend_schema_field(
    {
        "type": "object",
        "description": (
            "Semantic population filter compiled to HogQL by the training/inference harness. "
            "Supported kinds: 'performed_event_within_days' (users who did event in last N days), "
            "'person_first_seen_within_days' (new users by first-seen date), "
            "'active_not_performed_target' (active users who have NOT done the target event), "
            "'ever_performed_event' (users who have done the target event at least once)."
        ),
        "example": {"kind": "performed_event_within_days", "event": "$pageview", "days": 30},
    }
)
class PopulationSpecField(serializers.JSONField):
    pass


class ResolveTemplateRequestSerializer(serializers.Serializer):
    template_key = serializers.ChoiceField(
        choices=TEMPLATE_KEY_CHOICES,
        help_text="Template to resolve. The templates endpoint lists each one with its description. Required.",
    )
    target_event = serializers.CharField(
        required=False,
        allow_blank=False,
        help_text=(
            "Event name to use as the prediction target. "
            "Required for 'feature_adoption' and 'repeat_key_behavior'. "
            "Optional override for activity-based templates ('likely_active_soon', "
            "'at_risk_of_inactivity', 'return_after_first_use'); omit to use the auto-resolved event. "
            "To predict an action, create the pipeline with target_definition after resolving."
        ),
    )
    horizon_days = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=365,
        help_text="Override the template's default prediction horizon in days.",
    )


class ResolvedTemplateSerializer(serializers.Serializer):
    template_key = serializers.ChoiceField(
        choices=TEMPLATE_KEY_CHOICES,
        help_text="The template key that was resolved. Pass it back to re-resolve with a different target_event.",
    )
    display_name = serializers.CharField(help_text="Human-readable template name.")
    description = serializers.CharField(help_text="What this template predicts.")
    suggested_name = serializers.CharField(help_text="Suggested pipeline name. Pass as 'name' to autoresearch-create.")
    target_event = serializers.CharField(
        help_text=(
            "Resolved target event. Pass as 'target_event' to autoresearch-create. "
            "For activity-based templates this is the auto-resolved activity event (or your override)."
        ),
    )
    resolved_activity_event = serializers.CharField(
        allow_null=True,
        help_text=(
            "Activity event found in your event schema, populated only for templates that "
            "auto-resolve the target ('likely_active_soon', 'at_risk_of_inactivity', "
            "'return_after_first_use'). Null for templates where you supply target_event directly."
        ),
    )
    activity_event_alternatives = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Other viable activity events found in your schema. "
            "If the resolved event is not the right signal, re-resolve with one of these as target_event."
        ),
    )
    horizon_days = serializers.IntegerField(help_text="Resolved prediction horizon in days.")
    training_lookback_days = serializers.IntegerField(
        help_text=(
            "Training lookback in days, sized so the horizon leaves room for training examples. "
            "Pass as 'training_lookback_days' to autoresearch-create."
        ),
    )
    training_population = PopulationSpecField(
        help_text=("Resolved training population filter. Pass as 'training_population' to autoresearch-create."),
    )
    inference_population = PopulationSpecField(
        help_text=(
            "Resolved inference (daily scoring) population filter. "
            "Pass as 'inference_population' to autoresearch-create."
        ),
    )
    output_person_property = serializers.CharField(
        help_text="Suggested person property name for prediction scores. Pass as 'output_person_property' to autoresearch-create.",
    )
    notes = serializers.CharField(help_text="Usage notes and guidance for interpreting this resolved config.")
