import json
from collections import defaultdict
from collections.abc import Sequence
from copy import deepcopy
from datetime import timedelta
from typing import Any, Optional, cast
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

import requests
import structlog
import posthoganalytics
from django_filters import BaseInFilter, CharFilter, FilterSet
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from opentelemetry import trace
from prometheus_client import Counter
from rest_framework import exceptions, serializers, status, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer

from posthog.api.app_metrics2 import AppMetricsMixin
from posthog.api.cdp_permissions import CDPPropertyAccessPermission
from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.log_entries import LogEntryMixin
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import SearchMatchTypeSerializerMixin, UserBasicSerializer
from posthog.api.utils import action, log_activity_from_viewset
from posthog.event_usage import AGENT_EVENT_SOURCES, EventSource, get_event_source
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.helpers.trigram_search import (
    DESCRIPTION_FIELD,
    MAX_SEARCH_LENGTH,
    NAME_FIELD,
    apply_trigram_search,
    drop_similar_when_exact_exists,
)
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.permissions import get_authenticator_scopes
from posthog.plugins.plugin_server_api import create_hog_invocation_test, rerun_hog_invocations

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.batch_exports.backend.facade import api as batch_exports_api
from products.batch_exports.backend.facade.contracts import InvalidBatchExportFilters
from products.cdp.backend.api.hog_function_template import HogFunctionTemplateSerializer
from products.cdp.backend.filters import DATA_WAREHOUSE_SOURCES
from products.cdp.backend.internal_events import (
    INTERNAL_EVENT_READ_SCOPES,
    alert_destination_edit_gate,
    generic_api_editable_alert_scopes,
    internal_event_read_scope,
    is_managed_alert_internal_event,
    is_reserved_internal_event,
)
from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.cdp.backend.models.hog_functions.hog_function import (
    MAX_EXECUTION_ORDER,
    TYPES_THAT_CAN_RERUN,
    TYPES_WITH_EXECUTION_ORDER,
    TYPES_WITH_JAVASCRIPT_SOURCE,
    HogFunction,
    HogFunctionState,
    HogFunctionType,
)
from products.cdp.backend.models.hog_functions.hog_function_revision import HogFunctionRevision
from products.cdp.backend.models.hog_functions.utils import humanize_hog_function_type
from products.cdp.backend.models.plugin import TranspilerError
from products.cdp.backend.presentation.hog_invocations.rerun import (
    HogInvocationRerunRequestSerializer,
    HogInvocationRerunResponseSerializer,
)
from products.cdp.backend.secret_reentry import (
    SecretReentry,
    carried_mapping_secrets,
    filled_secret_keys,
    guarded_content,
    in_worker_order,
    mapping_secret_values,
    replaces_stored_value,
    stored_secrets,
    worker_key_order,
)
from products.cdp.backend.services.destination_test_runs import (
    destination_test_run_context,
    record_test_run_request_origins,
    sends_real_requests,
    without_request_origins,
)
from products.cdp.backend.services.hog_function_content import comparable_content
from products.cdp.backend.services.icons import CDPIconsService
from products.cdp.backend.site_functions import get_transpiled_function
from products.cdp.backend.validation import (
    DUPLICATE_INPUT_KEYS_ERROR,
    MASKED_SECRET_VALUE,
    HogFunctionFiltersSerializer,
    InputsSchemaSerializer,
    InputsSerializer,
    MappingsSerializer,
    added_duplicate_input_keys,
    compile_hog,
    email_design_input_keys,
    exposes_secret_dictionary_keys,
    generate_template_bytecode,
    liquid_template_errors,
    mask_secret_input,
    masked_secret_input_keys,
    require_viewer_access_to_added_actions,
    reserved_functions_used,
)

# Maximum size of HOG code as a string in bytes (100KB)
MAX_HOG_CODE_SIZE_BYTES = 100 * 1024
# Maximum number of transformation functions per team
MAX_TRANSFORMATIONS_PER_TEAM = 20
# Log transformations execute per log record; volume is orders of magnitude higher than
# events, so the enabled cap starts much lower.
MAX_LOG_TRANSFORMATIONS_PER_TEAM = 5

# Per-type caps on *enabled* functions of types that run in the ingestion hot path
MAX_ENABLED_FUNCTIONS_PER_TEAM_BY_TYPE = {
    HogFunctionType.TRANSFORMATION: MAX_TRANSFORMATIONS_PER_TEAM,
    HogFunctionType.TRANSFORMATION_LOG: MAX_LOG_TRANSFORMATIONS_PER_TEAM,
}

# Gates creation of log transformations while the feature rolls out; sync with
# FEATURE_FLAGS.LOGS_TRANSFORMATIONS on the frontend
LOGS_TRANSFORMATIONS_FEATURE_FLAG = "logs-transformations"

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)

# The config of a function: everything the draft cycle stages and publish promotes, and nothing
# else. Metadata (name, description, icon_url) and lifecycle (enabled, deleted, execution_order)
# always apply to the live row. The draft blob is a full snapshot of these fields so publish is a
# plain copy, not a merge.
DRAFT_CONTENT_FIELDS = ("hog", "inputs_schema", "inputs", "filters", "mappings", "masking")

# Compiled from the config fields above during validation, so they follow whichever row the config
# lands on and must never be written live by a draft-routed edit.
_DERIVED_CONTENT_FIELDS = frozenset({"bytecode", "transpiled"})

# `to_internal_value` re-injects these from the instance on every payload, so finding them in
# validated_data says nothing about what the caller actually asked to change.
_INJECTED_UPDATE_FIELDS = frozenset({"team", "type", "template_id"})

ENABLE_WITH_OPEN_DRAFT_MESSAGE = (
    "This function has config staged for review. Publish or discard it before enabling, so you don't "
    "turn on config nobody looked at."
)

SECRET_REENTRY_FLAG = "cdp-secret-host-binding"
SECRET_REENTRY_MESSAGE = "Enter this secret again to save changes to the code, inputs or mappings."
MAPPING_SECRET_MESSAGE = (
    "A mapping still holds a saved secret. Remove it from the mapping to save changes to the code, inputs or mappings."
)
# Marks a draft's staged secret that a draft edit entered. Validation drops the field, so it never goes live.
STAGED_SECRET_ENTERED = "entered"
SECRET_REENTRY_COUNTER = Counter(
    "posthog_cdp_secret_reentry_total",
    "Saves that change the code, inputs or mappings of a function with a stored secret input, by outcome and by the API surface that saved them.",
    labelnames=["outcome", "surface"],
)

# The confirm token makes the publish preview structurally unskippable: only the preview mints it,
# and it signs both sides of the publish, so a valid token proves the caller saw what publishing
# would change. Signing the live timestamp too is what stops a publish from silently discarding a
# concurrent web edit: the draft is a full snapshot, so it overwrites whatever landed since.
PUBLISH_CONFIRM_TOKEN_MAX_AGE = timedelta(minutes=15)
_PUBLISH_CONFIRM_SALT = "hogfunction-publish"


def _publish_confirm_value(hog_function: HogFunction) -> str:
    draft_updated_at = hog_function.draft_updated_at.isoformat() if hog_function.draft_updated_at else ""
    updated_at = hog_function.updated_at.isoformat() if hog_function.updated_at else ""
    return f"{hog_function.id}:{draft_updated_at}:{updated_at}"


def mint_publish_confirm_token(hog_function: HogFunction) -> str:
    return TimestampSigner(salt=_PUBLISH_CONFIRM_SALT).sign(_publish_confirm_value(hog_function))


def split_content_secrets(content: dict) -> dict:
    """Move secret input values out of a config snapshot into a separate map, mutating `content`.

    Mirrors `HogFunction.move_secret_inputs` for the draft: a draft's secrets belong in
    `draft_encrypted_inputs`, never in the plaintext snapshot that feeds the API response and the
    revision history.
    """
    inputs = content.get("inputs")
    if not isinstance(inputs, dict):
        return {}
    secret_keys = {
        schema["key"]
        for schema in content.get("inputs_schema") or []
        if isinstance(schema, dict) and schema.get("secret") and "key" in schema
    }
    content["inputs"] = {key: value for key, value in inputs.items() if key not in secret_keys}
    return {key: value for key, value in inputs.items() if key in secret_keys}


def mask_config_secrets(content: dict) -> dict:
    content = deepcopy(content)
    for config in [content, *(content.get("mappings") or [])]:
        if not isinstance(config, dict):
            continue
        schemas = config.get("inputs_schema") or []
        secret_keys = {schema["key"] for schema in schemas if schema.get("secret") and "key" in schema}
        dictionary_keys = {schema.get("key") for schema in schemas if exposes_secret_dictionary_keys(schema, schemas)}
        for schema in schemas:
            if schema.get("key") in secret_keys:
                schema.pop("default", None)
        inputs = config.get("inputs") or {}
        for key in secret_keys:
            if key in inputs:
                inputs[key] = mask_secret_input(inputs[key], key in dictionary_keys)
        if secret_keys and "transpiled" in content:
            content["transpiled"] = None
    return content


REVISION_READ_ACTIONS = ("revisions", "revision_detail")
# Actions that replay or show the payloads a destination handled in the past, under any earlier config.
PAYLOAD_HISTORY_ACTIONS = frozenset({"rerun", "logs"})


def _hog_falsy_literal(value: Any) -> bool:
    """Whether the Hog VM reads this input value as false. It uses JavaScript truthiness, so the string "false"
    is true, and a template string is only known when it runs, so it never counts as false here."""
    if value is None or value is False or value == "":
        return True
    return isinstance(value, int | float) and not isinstance(value, bool) and value == 0


def _event_ids(filters: Any) -> set[str]:
    events = filters.get("events") if isinstance(filters, dict) else None
    if not isinstance(events, list):
        return set()
    return {event["id"] for event in events if isinstance(event, dict) and isinstance(event.get("id"), str)}


def snapshot_hog_function_content(hog_function: HogFunction) -> dict:
    snapshot = {field: getattr(hog_function, field) for field in DRAFT_CONTENT_FIELDS}
    # Defensively strip: a row written before secret inputs were encrypted still has plaintext
    # values in `inputs`, and this snapshot feeds revision content, which must never carry secrets.
    split_content_secrets(snapshot)
    return snapshot


def _named_warehouse_tables(entries: Any) -> list[Any]:
    """The warehouse tables a filters blob actually names, ignoring the picker's placeholder row.

    Matches the placeholder rule `HogFunctionFiltersSerializer.validate` applies moments later
    (products/cdp/backend/validation.py): it drops any entry named "Select a table" outright, regardless of
    whether that entry also carries a `table_name`. Checking `table_name` alone here would accept
    `{"name": "Select a table", "table_name": "x"}` — the serializer would still strip it a moment
    later, leaving `data_warehouse: []` stored despite this check having passed.
    """
    if not isinstance(entries, list):
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("table_name") and entry.get("name") != "Select a table"
    ]


def _worker_error_messages(response: requests.Response) -> list[str]:
    """The CDP worker's own description of a failed test invocation, as a list of messages."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        for key in ("errors", "error", "detail"):
            value = body.get(key)
            if isinstance(value, list):
                return [str(item) for item in value]
            if value:
                return [str(value)]
    text = (response.text or "").strip()
    return [text] if text else [f"The worker returned {response.status_code}."]


def supplied_input_keys(raw_inputs: Any) -> set[str]:
    """Unlike `entered_secret_input_keys`, a dictionary counts when it still holds some masked entries."""
    if not isinstance(raw_inputs, dict):
        return set()
    return {
        key
        for key, item in raw_inputs.items()
        if isinstance(item, dict) and "value" in item and not (item.get("secret") and _only_masked(item["value"]))
    }


def _only_masked(value: Any) -> bool:
    if isinstance(value, dict):
        return bool(value) and all(entry == MASKED_SECRET_VALUE for entry in value.values())
    return value == MASKED_SECRET_VALUE


def entered_secret_input_keys(raw_inputs: Any) -> set[str]:
    """Input keys whose request value replaces the stored secret. A dictionary secret sent with some
    entries still masked keeps those stored entries, so it does not count as entered."""
    if not isinstance(raw_inputs, dict):
        return set()
    return {
        key
        for key, item in raw_inputs.items()
        if isinstance(item, dict)
        and "value" in item
        and item["value"] != MASKED_SECRET_VALUE
        and not (isinstance(item["value"], dict) and MASKED_SECRET_VALUE in item["value"].values())
    }


def _raise_secret_reentry(errors: Any) -> None:
    """Re-raise a test run's secret refusal as a save would, because the raw errors the test run returns drop its code."""
    configuration_errors = errors.get("configuration") if isinstance(errors, dict) else None
    inputs_errors = configuration_errors.get("inputs") if isinstance(configuration_errors, dict) else None
    if not isinstance(inputs_errors, dict):
        return
    refused = {
        key: str(error)
        for key, error in inputs_errors.items()
        if getattr(error, "code", None) == "secret_reentry_required"
    }
    if refused:
        raise serializers.ValidationError({"inputs": refused}, code="secret_reentry_required")


def _templating_of(held: Any) -> dict[str, Any]:
    templating = held.get("templating") if isinstance(held, dict) else None
    return {"templating": templating} if templating else {}


def _draft_with_entered_secrets(draft: dict, entered: Optional[dict], held_secrets: dict) -> dict:
    """The draft to publish, with the secrets the publisher entered again. Only secrets the draft already
    holds are taken, so publishing can't change config or add a secret the preview didn't show. An entered
    secret keeps the templating of the held one, because the dialog asks only for the value."""
    if not entered:
        return dict(draft)
    secret_keys = {
        schema["key"]
        for schema in draft.get("inputs_schema") or []
        if isinstance(schema, dict) and schema.get("secret") and "key" in schema
    }
    errors = {}
    for key, item in entered.items():
        held = held_secrets.get(key)
        if key not in secret_keys or not held:
            errors[key] = "Only a secret the draft already holds can be entered when publishing."
        elif _has_masked_value(item["value"]):
            # A masked value keeps the stored one, so it would publish without re-entry, even in a new order.
            errors[key] = "Enter the secret's value. A masked value can't be published."
        elif _is_blank_secret(item["value"]):
            errors[key] = "Enter a value for the secret."
        elif not _has_held_shape(item["value"], held.get("value") if isinstance(held, dict) else None):
            errors[key] = "Enter the same entries the secret holds, so publishing adds or drops none."
    if errors:
        raise exceptions.ValidationError({"inputs": errors})
    entered_inputs = {
        key: {"value": item["value"], **_templating_of(held_secrets[key])} for key, item in entered.items()
    }
    return {**draft, "inputs": {**(draft.get("inputs") or {}), **entered_inputs}}


def _has_held_shape(value: str | dict[str, str], held_value: Any) -> bool:
    if isinstance(held_value, dict):
        return isinstance(value, dict) and value.keys() == held_value.keys()
    return isinstance(value, str)


def _has_masked_value(value: str | dict[str, str]) -> bool:
    return MASKED_SECRET_VALUE in value.values() if isinstance(value, dict) else value == MASKED_SECRET_VALUE


def _is_blank_secret(value: str | dict[str, str]) -> bool:
    # A stored dictionary can hold empty entries, such as an optional header, so its entries may be entered empty.
    if isinstance(value, dict):
        return not value
    return not value.strip()


def secret_reentry_enforced(team: Team) -> bool:
    return bool(
        posthoganalytics.feature_enabled(
            SECRET_REENTRY_FLAG,
            str(team.uuid),
            groups={"organization": str(team.organization_id)},
            group_properties={
                "organization": {"id": str(team.organization_id), "created_at": team.organization.created_at}
            },
            send_feature_flag_events=False,
        )
    )


def _in_jsonb_key_order(value: Any) -> Any:
    """Postgres `jsonb` stores object keys shortest first, then bytewise. A test run is not stored, so ordering it the
    same way runs it as the saved function would run, which the secret re-entry comparison assumes."""
    if isinstance(value, dict):
        ordered = sorted(value.items(), key=lambda item: _jsonb_key_rank(str(item[0])))
        return {key: _in_jsonb_key_order(entry) for key, entry in ordered}
    if isinstance(value, list):
        return [_in_jsonb_key_order(entry) for entry in value]
    return value


def _jsonb_key_rank(key: str) -> tuple[int, bytes]:
    encoded = key.encode("utf-8", "surrogatepass")
    return len(encoded), encoded


class CanonicalConfigSerializer(serializers.Serializer):
    """Validates a function's inputs, schema and mappings the way a save does, so two configs compare alike."""

    inputs_schema = InputsSchemaSerializer(required=False, unique_keys=False, help_text="The input schema.")
    inputs = InputsSerializer(required=False, help_text="The inputs, secrets included.")
    mappings = serializers.ListField(
        child=MappingsSerializer(), required=False, allow_null=True, help_text="The mappings."
    )


def _with_templating_of(inputs: Any, raw_inputs: Any) -> Any:
    if not isinstance(inputs, dict) or not isinstance(raw_inputs, dict):
        return inputs
    return {
        key: {**item, "templating": (raw_inputs.get(key) or {}).get("templating")}
        if isinstance(item, dict) and isinstance(raw_inputs.get(key), dict)
        else item
        for key, item in inputs.items()
    }


def _draft_guarded_content(content: dict, secrets: dict) -> str:
    secret_keys = set(secrets) | {
        str(schema.get("key"))
        for schema in content.get("inputs_schema") or []
        if isinstance(schema, dict) and schema.get("secret")
    }
    return guarded_content(
        content.get("hog"), content.get("inputs"), content.get("inputs_schema"), content.get("mappings"), secret_keys
    )


def _without_entered_mark(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return entry
    return {key: value for key, value in entry.items() if key != STAGED_SECRET_ENTERED}


def _secret_json(entry: Any) -> str:
    # As JSON, because Python equates `True` with `1`, which the worker reads differently. A dictionary secret's
    # entry order counts too, because the worker reads its entries in that order.
    if isinstance(entry, dict) and "value" in entry:
        entry = {**entry, "value": in_worker_order(entry["value"])}
    return json.dumps(entry, default=str, sort_keys=True)


def draft_changed_fields(hog_function: HogFunction) -> list[str]:
    """Which config fields publishing this draft would change. Both sides are compared secret-free
    and without derived values, with staged secrets reported as an `inputs` change."""
    live = comparable_content(snapshot_hog_function_content(hog_function))
    draft = comparable_content(hog_function.draft or {})
    changed = [field for field in DRAFT_CONTENT_FIELDS if draft.get(field) != live.get(field)]

    staged_secrets = hog_function.draft_encrypted_inputs or {}
    live_secrets = hog_function.encrypted_inputs or {}
    if "inputs" not in changed and any(
        live_secrets.get(key) != _without_entered_mark(value) for key, value in staged_secrets.items()
    ):
        changed.append("inputs")
    return sorted(changed)


class StaleHogFunctionUpdateError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This function changed since you previewed the publish, either the draft or the live config. "
        "Preview again to see where things stand now."
    )
    default_code = "stale_update"


class DraftExistsError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This function has an open draft. Publish or discard it first, or pass overwrite=true to "
        "replace it with the restored revision."
    )
    default_code = "draft_exists"


class DraftChangedError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "The staged draft changed since this restore was confirmed. Review the draft, then restore again."
    default_code = "draft_changed"


class HogFunctionStatusSerializer(serializers.Serializer):
    state = serializers.ChoiceField(choices=[state.value for state in HogFunctionState])
    tokens: serializers.IntegerField = serializers.IntegerField()


class HogFunctionMinimalSerializer(SearchMatchTypeSerializerMixin, serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True)
    status = HogFunctionStatusSerializer(read_only=True, required=False, allow_null=True)
    template = HogFunctionTemplateSerializer(read_only=True)

    class Meta:
        model = HogFunction
        fields = [
            "id",
            "type",
            "name",
            "description",
            "created_at",
            "created_by",
            "updated_at",
            "enabled",
            "hog",
            "filters",
            "icon_url",
            "template",
            "status",
            "execution_order",
            "search_match_type",
            "draft_updated_at",
        ]
        read_only_fields = fields
        extra_kwargs = {
            "draft_updated_at": {
                "help_text": "When config was last staged for review, or null when nothing is staged.",
            },
        }


class HogFunctionMaskingSerializer(serializers.Serializer):
    ttl = serializers.IntegerField(
        required=True,
        min_value=60,
        max_value=60 * 60 * 24,
        help_text="Time-to-live in seconds for the masking cache (60–86400).",
    )
    threshold = serializers.IntegerField(
        required=False, allow_null=True, help_text="Optional threshold count before masking applies."
    )
    hash = serializers.CharField(required=True, help_text="Hog expression used to compute the masking hash.")
    bytecode = serializers.JSONField(
        required=False, allow_null=True, help_text="Compiled bytecode for the hash expression. Auto-generated."
    )

    def validate(self, attrs):
        # A PATCH makes nested serializers partial too, and masking is always stored as a whole object.
        missing = {
            name: [field.error_messages["required"]]
            for name, field in self.fields.items()
            if field.required and name not in attrs
        }
        if missing:
            raise serializers.ValidationError(missing, code="required")

        attrs["bytecode"] = generate_template_bytecode(attrs["hash"], input_collector=set())

        return super().validate(attrs)


def _stored_mapping_for(mapping: dict, index: int, stored_mappings: list[dict]) -> Optional[dict]:
    # Only a stored mapping with the same name counts as this mapping's earlier version. Position breaks
    # ties between equal names, so a new mapping placed where an old one was cannot take its allowance.
    candidates = [stored for stored in stored_mappings if stored.get("name") == mapping.get("name")]
    if index < len(stored_mappings) and any(stored is stored_mappings[index] for stored in candidates):
        return stored_mappings[index]
    return candidates[0] if len(candidates) == 1 else None


_AlertMarkers = tuple[frozenset[tuple[object, object]], frozenset[str]]


def _managed_alert_markers(filters: Optional[dict]) -> Optional[_AlertMarkers]:
    """The parts of a filter set that make a destination alert-owned: the managed alert events it
    follows and the alert_id properties that pin it to an alert. None when it follows no managed
    alert event. The alert layer finds a destination by its event ids and alert_id values, so a
    change to those strands the row; the rest of the alert_id entry counts too, since another
    operator or property type would make the row fire for other alerts."""
    filters = filters or {}
    events = frozenset(
        (event_filter.get("id"), event_filter.get("type"))
        for event_filter in filters.get("events") or []
        if isinstance(event_filter, dict) and is_managed_alert_internal_event(event_filter.get("id"))
    )
    if not events:
        return None
    alert_ids = frozenset(
        json.dumps(property_filter, sort_keys=True)
        for property_filter in filters.get("properties") or []
        if isinstance(property_filter, dict) and property_filter.get("key") == "alert_id"
    )
    return events, alert_ids


class HogFunctionSerializer(HogFunctionMinimalSerializer):
    # The request's inputs before the stored ones fill in what it left out, so a secret counts as
    # entered or supplied only when the caller sent it.
    requested_inputs: Any = None

    template = HogFunctionTemplateSerializer(read_only=True)
    base_updated_at = serializers.DateTimeField(
        write_only=True,
        required=False,
        help_text=(
            "Optimistic concurrency: the updated_at (or draft_updated_at when editing a staged draft) "
            "you last read. If the stored side is newer, the write fails with 409 instead of "
            "overwriting the concurrent edit. Omit to overwrite unconditionally."
        ),
    )
    masking = HogFunctionMaskingSerializer(
        required=False,
        allow_null=True,
        help_text="PII masking configuration with TTL, threshold, and hash expression.",
    )
    type = serializers.ChoiceField(
        choices=HogFunctionType.choices,
        required=False,
        allow_null=True,
        help_text="Function type: destination, site_destination, internal_destination, source_webhook, warehouse_source_webhook, site_app, transformation, or transformation_log.",
    )
    inputs_schema = InputsSchemaSerializer(
        required=False,
        unique_keys=False,
        help_text="Schema defining the configurable input parameters for this function.",
    )
    inputs = InputsSerializer(required=False, help_text="Values for each input defined in inputs_schema.")
    mappings = serializers.ListField(
        child=MappingsSerializer(),
        required=False,
        allow_null=True,
        help_text="Event-to-destination field mappings. Only for destination and site_destination types.",
    )
    filters = HogFunctionFiltersSerializer(
        required=False, help_text="Event filters that control which events trigger this function."
    )
    _create_in_folder = serializers.CharField(required=False, allow_blank=True, write_only=True)

    class Meta:
        model = HogFunction
        fields = [
            "id",
            "type",
            "name",
            "description",
            "created_at",
            "created_by",
            "updated_at",
            "enabled",
            "deleted",
            "hog",
            "bytecode",
            "transpiled",
            "inputs_schema",
            "inputs",
            "filters",
            "masking",
            "mappings",
            "icon_url",
            "template",
            "template_id",
            "status",
            "execution_order",
            "_create_in_folder",
            "batch_export_id",
            "search_match_type",
            "version",
            "draft",
            "draft_updated_at",
            "base_updated_at",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "created_by",
            "updated_at",
            "bytecode",
            "transpiled",
            "template",
            "status",
            "version",
            "draft",
            "draft_updated_at",
        ]
        extra_kwargs = {
            "hog": {
                "required": False,
                "help_text": "Source code. Hog language for most types; TypeScript for site_destination and site_app.",
            },
            "inputs_schema": {"required": False},
            "template_id": {
                "write_only": True,
                "help_text": "ID of the template to create this function from.",
            },
            "deleted": {
                "write_only": True,
                "help_text": "Soft-delete flag. Set to true to archive the function.",
            },
            "type": {"required": True},
            "name": {"help_text": "Display name for the function."},
            "description": {"help_text": "Human-readable description of what this function does."},
            "enabled": {"help_text": "Whether the function is active and processing events."},
            "icon_url": {"help_text": "URL for the function's icon displayed in the UI."},
            "execution_order": {"help_text": "Execution priority for transformations. Lower values run first."},
            "version": {"help_text": "Incremented every time the live config changes. See the revisions endpoint."},
            "draft": {
                "help_text": (
                    "Config staged for review but not live yet: a full snapshot of hog, inputs_schema, inputs, "
                    "filters, mappings and masking. Null when nothing is staged. Publish or discard it to clear."
                )
            },
            "draft_updated_at": {
                "help_text": "When config was last staged for review, or null when nothing is staged.",
            },
        }

    def _validate_template_is_creatable(self, template: HogFunctionTemplate) -> None:
        # Hidden templates are internal building blocks (e.g. the native email destination) that the
        # workflow editor renders but that are never offered as standalone destinations. Block creating a
        # function from one via this API/MCP entirely — they are not a supported destination type.
        if template.status == "hidden":
            raise serializers.ValidationError(
                {
                    "template_id": f"Template '{template.template_id}' is internal and cannot be used to create a function."
                }
            )

    def _validate_hidden_template_not_enabled(self, attrs: dict, is_create: bool) -> None:
        # Creating from a hidden template is already blocked outright. For an existing function built from
        # one (the unsupported standalone destinations this PR is about), allow disabling and deleting so it
        # can be cleaned up, but never let it stay enabled — block any update that would leave it enabled,
        # including content edits (hog/inputs/filters) that omit `enabled` while it is currently on.
        if is_create or not isinstance(self.instance, HogFunction) or attrs.get("deleted") is True:
            return
        if attrs.get("enabled", self.instance.enabled) is not True:
            return
        template = HogFunctionTemplate.get_template(self.instance.template_id) if self.instance.template_id else None
        if template is not None and template.status == "hidden":
            raise serializers.ValidationError(
                {
                    "enabled": "This function was created from an internal template and can only be disabled or deleted, not kept enabled."
                }
            )

    def _validate_no_reserved_functions(self, attrs: dict) -> None:
        # The worker's async function registry is global, so `sendEmail` and its peers run from any
        # function that names them, and a call from user-authored code kills the worker process.
        # These functions are reached legitimately through a hidden template, so a template's own
        # calls stay allowed. That keeps a function built from one editable, disableable and
        # deletable, which is how such a function gets cleaned up.
        used = reserved_functions_used(attrs["hog"])
        if not used:
            return

        template_id = attrs.get("template_id") or (
            self.instance.template_id if isinstance(self.instance, HogFunction) else None
        )
        template = HogFunctionTemplate.get_template(template_id) if template_id else None
        allowed = reserved_functions_used(template.code) if template and template.code else set()

        unexpected = used - allowed
        if unexpected:
            names = ", ".join(sorted(unexpected))
            raise serializers.ValidationError(
                {
                    "hog": f"Reserved for PostHog's own use and not callable from a function's code: {names}. "
                    "Use the matching workflow step or destination template instead."
                }
            )

    def _stored_function(self) -> Optional[HogFunction]:
        """The saved function this data changes. A test run validates a nested serializer that has no
        instance of its own, so the view passes the function in the context."""
        instance = self.context.get("instance", self.instance)
        return instance if isinstance(instance, HogFunction) else None

    # NOTE: All pre-validation should be done here such as loading the template info etc.
    def to_internal_value(self, data):
        # Copy before filling in defaults below: `data` is `request.data` itself, and injecting
        # inputs/inputs_schema/filters into it made every metadata-only PATCH look to the viewset like
        # a config edit. It also means a form-encoded (immutable QueryDict) payload no longer 500s.
        data = {**data}
        self.initial_data = data
        self.requested_inputs = data.get("inputs")
        team = self.context["get_team"]()
        is_create = self.context.get("is_create") or (
            self.context.get("view") and self.context["view"].action == "create"
        )
        instance = cast(Optional[HogFunction], self.context.get("instance", self.instance))

        # Override some default values from the instance that should always be set
        inputs_provided = "inputs" in data
        inputs_schema_provided = "inputs_schema" in data
        data["type"] = data.get("type", instance.type if instance else "destination")
        data["template_id"] = instance.template_id if instance else data.get("template_id")
        # A draft edit is validated against the inputs the draft holds, so a secret the draft no longer declares is
        # not recovered from the live function into the draft's plaintext inputs.
        staged_draft = (instance.draft or {}) if instance and self.context.get("stages_draft") else {}
        data["inputs_schema"] = data.get(
            "inputs_schema", staged_draft.get("inputs_schema", instance.inputs_schema if instance else [])
        )
        # Validation writes into the input items it reads, so the stored row gets copies.
        data["inputs"] = data.get("inputs", deepcopy(staged_draft.get("inputs", instance.inputs if instance else {})))

        # Always ensure filters is initialized as an empty object if it's null
        data["filters"] = data.get("filters", instance.filters if instance else {}) or {}

        # Set some context variables that are used in the sub validators
        self.context["function_type"] = data["type"]
        # Uncompilable filters only block saves that leave the function enabled - disabling or
        # deleting must stay possible even when e.g. the team's test account filters have since
        # gained a cohort that real-time filters can't evaluate. Coerce via BooleanField so
        # form-encoded string values ("true"/"false") are read correctly, not by Python truthiness.
        to_bool = serializers.BooleanField().to_internal_value
        deleted = to_bool(data["deleted"]) if data.get("deleted") is not None else False
        enabled = (
            to_bool(data["enabled"]) if data.get("enabled") is not None else (instance.enabled if instance else False)
        )
        self.context["function_will_be_enabled"] = False if deleted else enabled
        # Warehouse sources deliver the row under event.properties, so input templates may use the
        # `{record.x}` alias — flag it so the inputs serializer rewrites it on compile.
        self.context["is_dwh_source"] = data["filters"].get("source") in DATA_WAREHOUSE_SOURCES
        # Materialized views are a newer source than warehouse tables, so nothing was saved before
        # the consumer matched on the selected table. That lets us require a selection here, where
        # an empty list still has to mean "every table" for the older source.
        #
        # Counts entries that name a table rather than entries that exist: the filters serializer
        # drops the picker's "Select a table" placeholder, so a placeholder-only list arrives here
        # non-empty and leaves it empty, which the consumer reads as "every view".
        if (
            data["filters"].get("source") == "data-warehouse-view"
            and self.context["function_will_be_enabled"]
            and not _named_warehouse_tables(data["filters"].get("data_warehouse"))
        ):
            raise serializers.ValidationError({"filters": "Select the materialized view to trigger on."})
        secret_inputs = deepcopy(instance.encrypted_inputs or {}) if instance else {}
        if instance and (self.context.get("use_draft") or self.context.get("stages_draft")):
            # A draft test run and a later draft edit recover masked entries from the staged secret, so they
            # do not revert to the live one.
            secret_inputs.update(deepcopy(instance.draft_encrypted_inputs or {}))
        self.context["encrypted_inputs"] = secret_inputs

        template = None
        if data["template_id"]:
            template = HogFunctionTemplate.get_template(data["template_id"])
            if not template:
                properties = {"team_id": team.id, "template_id": data.get("template_id")}
                if instance and instance.id:
                    properties["hog_function_id"] = instance.id
                capture_exception(
                    Exception(f"No template found for id '{data['template_id']}'"), additional_properties=properties
                )

                raise serializers.ValidationError({"template_id": f"No template found for id '{data['template_id']}'"})

            # A test run of an unsaved function takes template_id from the caller, and the template decides
            # which reserved functions the code may call, so it gets the same check as a create.
            is_unsaved_test = (
                instance is None and self.context.get("view") and self.context["view"].action == "invocations"
            )
            if is_unsaved_test:
                self._validate_template_is_creatable(template)

        if is_create:
            # Set defaults for new functions
            data["inputs_schema"] = data.get("inputs_schema") or []
            data["inputs"] = data.get("inputs") or {}
            data["mappings"] = data.get("mappings") or None

            # Handle template values
            template_id = data.get("template_id")
            if template_id:
                template = HogFunctionTemplate.objects.get(template_id=data["template_id"])
                if template:
                    self._validate_template_is_creatable(template)
                    data["hog"] = data.get("hog") or template.code
                    data["inputs_schema"] = data.get("inputs_schema") or template.inputs_schema
                    data["inputs"] = data.get("inputs") or {}
                    data["icon_url"] = data.get("icon_url") or template.icon_url
                    data["description"] = data.get("description") or template.description
                    data["name"] = data.get("name") or template.name

        self.context["top_level_email_input_keys"] = email_design_input_keys(data.get("inputs_schema"))
        view = self.context.get("view")
        if (
            isinstance(instance, HogFunction)
            and view is not None
            and hasattr(view, "_will_route_update_to_draft")
            and view._will_route_update_to_draft(instance)
        ):
            self.context["skip_liquid_validation"] = True
        elif (
            isinstance(instance, HogFunction)
            and instance.enabled
            and not instance.deleted
            and not inputs_provided
            and not inputs_schema_provided
            and getattr(view, "action", None) != "publish"
        ):
            self.context["skip_top_level_liquid_validation"] = True
        return super().to_internal_value(data)

    # A legacy destination is only ever written by the plugin config migration. One created here would
    # supersede the plugin config it shares a template with, silently replacing it.
    UNCREATABLE_TYPE_ERRORS = {
        HogFunctionType.WAREHOUSE_SOURCE_WEBHOOK.value: "Cannot create or modify warehouse source webhook functions via this API.",
        HogFunctionType.LEGACY_DESTINATION.value: "Cannot create legacy destination functions via this API.",
    }
    # A migrated legacy destination stays editable, so a person can disable one that misbehaves
    UNEDITABLE_TYPES = {HogFunctionType.WAREHOUSE_SOURCE_WEBHOOK.value}

    def validate_type(self, value):
        is_create = bool(self.context.get("view")) and self.context["view"].action == "create"
        instance = cast(Optional[HogFunction], self.context.get("instance", self.instance))
        changing_type = instance is not None and instance.type != value

        if value in self.UNCREATABLE_TYPE_ERRORS and (is_create or changing_type or value in self.UNEDITABLE_TYPES):
            raise serializers.ValidationError(self.UNCREATABLE_TYPE_ERRORS[value])

        if is_create:
            return value

        if changing_type:
            raise serializers.ValidationError("Cannot modify the type of an existing function")
        return value

    def validate(self, attrs):
        team = self.context["get_team"]()
        attrs["team"] = team  # NOTE: This has to be done at this level
        hog_type = self.context["function_type"]
        is_create = self.context.get("is_create") or (
            self.context.get("view") and self.context["view"].action == "create"
        )

        instance = cast(Optional[HogFunction], self.context.get("instance", self.instance))
        current_filters = instance.filters if isinstance(instance, HogFunction) else {}
        proposed_filters = attrs.get("filters", current_filters)
        require_viewer_access_to_added_actions(
            self.context,
            {"filters": attrs.get("filters"), "mappings": attrs.get("mappings")},
            {"filters": instance.filters, "mappings": instance.mappings} if isinstance(instance, HogFunction) else None,
        )

        # `to_internal_value` injects the stored schema whenever the request omits it, so the field
        # itself cannot reject duplicate keys: a row saved before the rule could no longer be
        # disabled or deleted. Only keys this request adds a duplicate of are rejected.
        if added_duplicate_input_keys(attrs.get("inputs_schema"), instance.inputs_schema if instance else None):
            raise serializers.ValidationError({"inputs_schema": DUPLICATE_INPUT_KEYS_ERROR})
        stored_mappings = [m for m in (instance.mappings if instance else None) or [] if isinstance(m, dict)]
        for index, mapping in enumerate(attrs.get("mappings") or []):
            stored_mapping = _stored_mapping_for(mapping, index, stored_mappings)
            if added_duplicate_input_keys(mapping.get("inputs_schema"), (stored_mapping or {}).get("inputs_schema")):
                raise serializers.ValidationError(
                    {"mappings": {str(index): {"inputs_schema": [DUPLICATE_INPUT_KEYS_ERROR]}}}
                )

        was_enabled = isinstance(instance, HogFunction) and instance.enabled and not instance.deleted
        is_publish = getattr(self.context.get("view"), "action", None) == "publish"
        if (
            self.context.get("function_will_be_enabled")
            and (not was_enabled or is_publish)
            and "mappings" not in attrs
            and stored_mappings
        ):
            top_level_email_keys = email_design_input_keys(attrs.get("inputs_schema"))
            mapping_errors: dict[str, dict[str, dict[str, str]]] = {}
            for index, stored_mapping in enumerate(stored_mappings):
                errors = liquid_template_errors(
                    stored_mapping.get("inputs_schema") or [],
                    stored_mapping.get("inputs") or {},
                    self.context,
                    email_design_keys=top_level_email_keys,
                )
                if errors:
                    mapping_errors[str(index)] = {"inputs": errors}
            if mapping_errors:
                raise serializers.ValidationError({"mappings": mapping_errors})

        if not self.context.get("allow_managed_alert_destination"):
            # The alert API owns which alert a destination belongs to and removes a destination group
            # as a whole; a removed one is added back there, not restored here. Everything else about
            # the function stays editable here.
            current_markers = _managed_alert_markers(current_filters)
            if current_markers is not None and not all(
                generic_api_editable_alert_scopes(event_id) for event_id, _ in current_markers[0]
            ):
                raise serializers.ValidationError(
                    {"filters": "Alert notification destinations are managed through the alert API."}
                )
            if _managed_alert_markers(proposed_filters) != current_markers:
                message = (
                    "Alert notification destinations are managed through the alert API."
                    if current_markers is None
                    else "The alert this destination belongs to cannot be changed. "
                    "Manage it from the alert's notification settings."
                )
                raise serializers.ValidationError({"filters": message})
            if (
                isinstance(instance, HogFunction)
                and current_markers is not None
                and attrs.get("deleted", instance.deleted) != instance.deleted
            ):
                raise serializers.ValidationError(
                    {
                        "deleted": "Remove this destination from the alert's notification settings instead. "
                        "A removed destination is added back from there, not restored here."
                    }
                )

        reserved = sorted(
            {
                event_filter["id"]
                for event_filter in (proposed_filters or {}).get("events", [])
                if isinstance(event_filter, dict) and is_reserved_internal_event(event_filter.get("id"))
            }
        )
        if reserved:
            raise serializers.ValidationError(
                {"filters": f"{', '.join(reserved)} is reserved for the product that emits it."}
            )

        # Debug output lands in the shared log store, which a reader without the event's read scope can query.
        guarded = sorted(_event_ids(proposed_filters) & INTERNAL_EVENT_READ_SCOPES.keys())
        inputs = attrs.get("inputs", instance.inputs if isinstance(instance, HogFunction) else None) or {}
        debug_input = inputs.get("debug")
        debug_value = debug_input.get("value") if isinstance(debug_input, dict) else debug_input
        if guarded and not _hog_falsy_literal(debug_value):
            raise serializers.ValidationError(
                {"inputs": f"Destinations on {', '.join(guarded)} can't log debug output. Turn off the debug input."}
            )

        self._validate_hidden_template_not_enabled(attrs, bool(is_create))

        # Existing functions keep working (and can be updated/disabled) if the flag is
        # later turned off; only creation is gated.
        if is_create and hog_type == HogFunctionType.TRANSFORMATION_LOG:
            if not posthoganalytics.feature_enabled(
                LOGS_TRANSFORMATIONS_FEATURE_FLAG,
                str(team.uuid),
                groups={"organization": str(team.organization.id)},
                group_properties={
                    "organization": {
                        "id": str(team.organization.id),
                        "created_at": team.organization.created_at,
                    }
                },
                send_feature_flag_events=False,
            ):
                raise serializers.ValidationError({"type": "Log transformations are not enabled for this team."})

        # Check for transformation limit per team when the function will be enabled
        # We allow unlimited creation of disabled transformations as they don't run during ingestion
        enabled_cap = MAX_ENABLED_FUNCTIONS_PER_TEAM_BY_TYPE.get(hog_type)
        if enabled_cap is not None:
            # The cap covers the effective post-update state: restoring a soft-deleted
            # enabled function ({"deleted": false} with no "enabled" key) re-enters the
            # running set just like flipping enabled on, and must not bypass the limit.
            instance = self.instance if isinstance(self.instance, HogFunction) else None
            will_be_enabled = attrs.get("enabled", instance.enabled if instance else False)
            will_be_deleted = attrs.get("deleted", instance.deleted if instance else False)
            was_active = instance is not None and instance.enabled and not instance.deleted
            apply_limit = will_be_enabled and not will_be_deleted and not was_active

            if apply_limit:
                # Count enabled and non-deleted functions of the same type
                transformation_count = HogFunction.objects.filter(
                    team=team, type=hog_type, deleted=False, enabled=True
                ).count()

                if transformation_count >= enabled_cap:
                    raise serializers.ValidationError(
                        {
                            "type": f"Maximum of {enabled_cap} enabled {humanize_hog_function_type(hog_type)} functions allowed per team. Please contact support if you need this limit increased, or disable some existing ones."
                        }
                    )

        if attrs.get("mappings", None) is not None:
            # special case for items that migrate to mappings - we want to make sure event filters are not set
            if attrs.get("filters", None) is not None:
                attrs["filters"].pop("events", None)
                attrs["filters"].pop("actions", None)

            if hog_type not in ["site_destination", "destination"]:
                raise serializers.ValidationError({"mappings": "Mappings are only allowed for destinations."})

        if "hog" in attrs:
            # First check the raw code size before trying to compile/transpile it
            hog_code_size = len(attrs["hog"].encode("utf-8"))
            if hog_code_size > MAX_HOG_CODE_SIZE_BYTES:
                raise serializers.ValidationError(
                    {
                        "hog": f"HOG code exceeds maximum size of {MAX_HOG_CODE_SIZE_BYTES // 1024}KB. Please simplify your code or contact support if you need this limit increased."
                    }
                )

            if hog_type in TYPES_WITH_JAVASCRIPT_SOURCE:
                try:
                    # Validate transpilation using the model instance
                    instance = self.instance if isinstance(self.instance, HogFunction) else None
                    attrs["transpiled"] = get_transpiled_function(
                        HogFunction(
                            team=team,
                            hog=attrs["hog"],
                            filters=attrs["filters"],
                            inputs=attrs["inputs"],
                            inputs_schema=attrs.get("inputs_schema", instance.inputs_schema if instance else None),
                        )
                    )
                except TranspilerError:
                    raise serializers.ValidationError({"hog": "Error in TypeScript code"})
                attrs["bytecode"] = None
            else:
                self._validate_no_reserved_functions(attrs)
                attrs["bytecode"] = compile_hog(attrs["hog"], hog_type)
                attrs["transpiled"] = None

        if is_create:
            if not attrs.get("hog"):
                raise serializers.ValidationError({"hog": "Required."})

        self._require_secret_reentry(attrs, team)

        return attrs

    def _require_secret_reentry(self, attrs: dict, team: Team) -> None:
        instance = self._stored_function()
        if instance is None:
            return
        live_secrets = self.context.get("live_encrypted_inputs", instance.encrypted_inputs) or {}
        secrets = stored_secrets(instance.inputs, instance.inputs_schema, live_secrets)
        filled = filled_secret_keys(secrets)
        staged = self._staged_secrets(instance, live_secrets)
        draft_filled = filled_secret_keys(
            {
                key: entry
                for key, entry in (instance.draft_encrypted_inputs or {}).items()
                if key in staged and isinstance(entry, dict)
            }
        )
        mapping_secrets = mapping_secret_values(instance.mappings)
        if not filled and not draft_filled and not mapping_secrets:
            return

        inputs_schema = attrs.get("inputs_schema", instance.inputs_schema) or []
        declared = {schema["key"] for schema in inputs_schema if schema.get("secret")}
        was_declared = {schema.get("key") for schema in instance.inputs_schema or [] if schema.get("secret")}
        skipped = secrets.keys() | declared | was_declared
        # Validating a mapping compiles its filters, so mappings the request leaves out are compared as stored.
        sends_mappings = "mappings" in attrs
        stored = self._canonical_config(
            instance.inputs_schema, {**(instance.inputs or {}), **secrets}, instance.mappings, sends_mappings
        )
        saved = self._canonical_config(
            attrs.get("inputs_schema", instance.inputs_schema),
            attrs.get("inputs", stored["inputs"]),
            attrs.get("mappings", instance.mappings),
            sends_mappings,
        )
        before = guarded_content(instance.hog, stored["inputs"], stored["inputs_schema"], stored["mappings"], skipped)
        after = guarded_content(
            attrs.get("hog", instance.hog), saved["inputs"], saved["inputs_schema"], saved["mappings"], skipped
        )
        entered = entered_secret_input_keys(self.requested_inputs)
        requested = self.requested_inputs if isinstance(self.requested_inputs, dict) else {}
        # A draft can hold a stored secret in plaintext, so at publish and in a draft test run a key made public
        # passes only with a new value.
        checks_draft = "live_encrypted_inputs" in self.context or bool(self.context.get("use_draft"))
        # A dictionary sent with some entries still masked changes the entries it types, so it counts too.
        sent_secrets = {
            key for key in supplied_input_keys(requested) & declared if not _only_masked(requested[key]["value"])
        }
        if checks_draft and sent_secrets:
            # A draft edit entered its secrets for the secrets it saw, and the code can send one secret to an
            # address another one holds, so once a secret is typed each of them has to be typed in this request.
            # Whether the typed value matches the held one must not change the answer, or a refusal would tell
            # the caller that it does.
            staged = dict.fromkeys(staged, False)
        supplied = {
            key
            for key in supplied_input_keys(self.requested_inputs)
            if not checks_draft
            or key in declared
            or key not in secrets
            or requested[key].get("value") != secrets[key].get("value")
        }
        # A typed secret is an input change too, because the code can send one secret to an address another
        # one holds.
        # A masked dictionary that leaves out or reorders stored entries changes what the code reads, such as
        # `values(...)[0]`.
        reshaped = {
            key
            for key, item in requested.items()
            if isinstance(item, dict)
            and isinstance(item.get("value"), dict)
            and isinstance((secrets.get(key) or {}).get("value"), dict)
            and worker_key_order(item["value"]) != worker_key_order(secrets[key]["value"])
        }
        typed = (supplied & (declared | secrets.keys())) | staged.keys() | reshaped
        if before == after and not typed:
            return

        # A secret that is no longer declared secret is not encrypted again, so it passes only when the
        # request replaces the stored value, which `update` then drops.
        missing = sorted(
            key
            for key in filled | draft_filled
            if not staged.get(key) and key not in (entered if key in declared else supplied)
        )
        carried = carried_mapping_secrets(mapping_secrets, attrs.get("mappings", instance.mappings))

        stages_draft = bool(self.context.get("stages_draft"))
        if not missing and not carried:
            outcome = SecretReentry.REENTERED
        elif stages_draft:
            # Publishing runs this check again, against the draft's own staged secrets.
            outcome = SecretReentry.STAGED
        elif self._enforces_secret_reentry(team):
            outcome = SecretReentry.REFUSED
        else:
            outcome = SecretReentry.WOULD_REFUSE
        surface = "draft" if stages_draft else getattr(self.context.get("view"), "action", None) or "internal"
        SECRET_REENTRY_COUNTER.labels(outcome=outcome.value, surface=surface).inc()
        if outcome == SecretReentry.REFUSED:
            errors: dict[str, Any] = {"inputs": dict.fromkeys(missing, SECRET_REENTRY_MESSAGE)} if missing else {}
            if carried:
                errors["mappings"] = MAPPING_SECRET_MESSAGE
            raise serializers.ValidationError(errors, code="secret_reentry_required")

    def _canonical_config(
        self, inputs_schema: Any, inputs: Any, mappings: Any, validate_mappings: bool
    ) -> dict[str, Any]:
        """Inputs, schema and mappings as one full validation leaves them. The stored row and the request were
        validated at different times, partial or not, so comparing them raw counts that normalization, such as a
        dropped empty input or a filled-in default, as a change."""
        config: dict[str, Any] = {"inputs_schema": inputs_schema, "inputs": inputs, "mappings": mappings}
        # A part that no longer validates stays raw, so a save that changes nothing still asks for its secrets.
        parts = [
            {"inputs_schema": inputs_schema, "inputs": inputs},
            *([{"mappings": mappings}] if validate_mappings else []),
        ]
        for part in parts:
            # Validation writes into the input items it reads, which can be the stored row's own.
            # Normalizing needs no liquid check, and the save's own validation already ran it once.
            validated = CanonicalConfigSerializer(
                data=deepcopy(part), context={**self.context, "skip_liquid_validation": True}
            )
            if validated.is_valid():
                config.update({key: validated.validated_data.get(key) for key in part})
        # The worker evaluates an input with its own templating, not the schema's that validation copies onto it.
        config["inputs"] = _with_templating_of(config["inputs"], inputs)
        if validate_mappings and isinstance(config["mappings"], list) and isinstance(mappings, list):
            config["mappings"] = [
                {**mapping, "inputs": _with_templating_of(mapping.get("inputs"), raw.get("inputs"))}
                if isinstance(mapping, dict) and isinstance(raw, dict)
                else mapping
                for mapping, raw in zip(config["mappings"], mappings)
            ]
        return config

    def _staged_secrets(self, instance: HogFunction, live_secrets: dict) -> dict[str, bool]:
        """The draft's secrets that a draft edit entered or that differ from the live ones, each with whether a
        draft test run or a publish counts it as entered again."""
        if not (self.context.get("use_draft") or "live_encrypted_inputs" in self.context):
            return {}
        staged: dict[str, bool] = {}
        for key, entry in (instance.draft_encrypted_inputs or {}).items():
            if not isinstance(entry, dict):
                continue
            value, live = entry.get("value"), (live_secrets.get(key) or {}).get("value")
            entered = entry.get(STAGED_SECRET_ENTERED)
            if entered is True:
                staged[key] = True
            elif _secret_json({"value": value}) != _secret_json({"value": live}):
                staged[key] = False if entered is False else replaces_stored_value(value, live)
        return staged

    def _enforces_secret_reentry(self, team: Team) -> bool:
        if self.context.get("view") is None:
            return False
        if "enforces_secret_reentry" in self.context:
            return self.context["enforces_secret_reentry"]
        return secret_reentry_enforced(team)

    def to_representation(self, data: Any) -> dict:
        is_instance = isinstance(data, HogFunction)
        encrypted_inputs = data.encrypted_inputs or {} if is_instance else {}
        draft_encrypted_inputs = data.draft_encrypted_inputs or {} if is_instance else {}
        data = super().to_representation(data)

        inputs_schema = data.get("inputs_schema", []) or []
        inputs = data.get("inputs") or {}

        for schema in inputs_schema:
            if schema.get("secret"):
                # TRICKY: We used to store these inputs so we check both the encrypted and non-encrypted inputs
                has_value = encrypted_inputs.get(schema["key"]) or inputs.get(schema["key"])
                if has_value:
                    # Marker to indicate to the user that a secret is set
                    inputs[schema["key"]] = mask_secret_input(
                        has_value, exposes_secret_dictionary_keys(schema, inputs_schema)
                    )

        data["inputs"] = inputs
        data["draft"] = self._mask_draft_secrets(data.get("draft"), draft_encrypted_inputs, encrypted_inputs)

        return mask_config_secrets(data)

    @staticmethod
    def _mask_draft_secrets(
        draft: Optional[dict], draft_encrypted_inputs: dict, encrypted_inputs: dict
    ) -> Optional[dict]:
        # A draft's secret values live in draft_encrypted_inputs (falling back to the live ones on
        # publish), so the snapshot itself carries no secrets to hide — but the reader still needs to
        # know a secret is set. The stored secret goes back on a copy, so the instance's stored draft is
        # left alone, and `mask_config_secrets` masks it as it masks the live inputs.
        if not isinstance(draft, dict):
            return draft
        inputs = dict(draft.get("inputs") or {})
        for schema in draft.get("inputs_schema") or []:
            key = schema.get("key") if isinstance(schema, dict) else None
            if not key or not schema.get("secret"):
                continue
            stored = draft_encrypted_inputs.get(key) or encrypted_inputs.get(key) or inputs.get(key)
            if stored:
                inputs[key] = stored
        return mask_config_secrets({**draft, "inputs": inputs})

    def create(self, validated_data: dict, *args, **kwargs) -> HogFunction:
        # An in-process caller has no request to take the acting user from, so it passes
        # `created_by` to `save()` instead, or None for a function no person asked for.
        request = self.context.get("request")
        validated_data["created_by"] = validated_data.get("created_by") or (request.user if request else None)

        template_id = validated_data.get("template_id")
        if template_id:
            db_template = HogFunctionTemplate.objects.get(template_id=template_id)
            if not db_template:
                raise serializers.ValidationError({"template_id": f"No template found for id '{template_id}'"})
            validated_data["hog_function_template"] = db_template

        # Handle execution_order for types that run sequentially during ingestion
        if validated_data.get("type") in TYPES_WITH_EXECUTION_ORDER:
            requested_order = validated_data.get("execution_order")

            # For transformations, we need to determine the execution_order
            if requested_order is None:
                # If no order specified, add at the end
                validated_data["execution_order"] = self._get_next_execution_order(
                    validated_data["team"].id, validated_data["type"]
                )

            # Create the function with the execution_order
            return super().create(validated_data=validated_data)
        else:
            # For non-transformation types, just create normally
            return super().create(validated_data=validated_data)

    def _get_highest_execution_order(self, team_id: int, hog_type: str) -> int:
        """Get the highest execution_order among functions of the same type in a team."""
        highest_order = (
            HogFunction.objects.filter(team_id=team_id, type=hog_type, deleted=False)
            .order_by("-execution_order")
            .values_list("execution_order", flat=True)
            .first()
        )
        return highest_order or 0

    def _get_next_execution_order(self, team_id: int, hog_type: str) -> int:
        # Once a sibling holds the column's maximum, the function ties with it at the end of the
        # sequence, because a higher value overflows the smallint column
        return min(self._get_highest_execution_order(team_id, hog_type) + 1, MAX_EXECUTION_ORDER)

    def update(self, instance: HogFunction, validated_data: dict, *args, **kwargs) -> HogFunction:
        # Handle undeletion or re-enabling by placing at the end when needed
        if instance.type in TYPES_WITH_EXECUTION_ORDER and (
            (instance.deleted and validated_data.get("deleted") is False)
            or (
                not instance.enabled
                and validated_data.get("enabled") is True
                and "execution_order" not in validated_data
            )
        ):
            validated_data["execution_order"] = self._get_next_execution_order(instance.team_id, instance.type)

        # `move_secret_inputs` keeps a stored secret out of the plaintext column by refusing any key
        # that still has an encrypted value, and the save has no request to tell a replacement the
        # caller typed from the secret it must not expose, so that value would reach neither column.
        # Drop the superseded entry here, where the request says which keys carry a real value.
        # A staged edit saves only its metadata here, so its inputs must not touch the live secrets.
        supplied = supplied_input_keys(self.requested_inputs) if "inputs" in validated_data else set()
        schemas = validated_data.get("inputs_schema", instance.inputs_schema) or []
        secret_keys = {schema["key"] for schema in schemas if schema.get("secret")}
        stored_secrets = instance.encrypted_inputs or {}
        superseded = (supplied - secret_keys) & stored_secrets.keys()
        if superseded:
            instance.encrypted_inputs = {key: value for key, value in stored_secrets.items() if key not in superseded}

        # Standard update
        res: HogFunction = super().update(instance, validated_data)

        if res.enabled and res.status.get("state", 0) == HogFunctionState.DISABLED.value:
            res.set_function_status(HogFunctionState.DEGRADED.value)

        return res


class HogFunctionInvocationSerializer(serializers.Serializer):
    configuration = HogFunctionSerializer(
        write_only=True,
        required=False,
        help_text="Function configuration to test. Omit it to test the saved function, or set use_draft to test its staged draft.",
    )
    use_draft = serializers.BooleanField(
        default=False,
        write_only=True,
        help_text=(
            "Test the function's staged draft instead of passing a configuration. Staged secret inputs "
            "are used; secrets the draft doesn't change fall back to the live values. 400 when nothing "
            "is staged."
        ),
    )
    globals = serializers.DictField(
        write_only=True, required=False, help_text="Mock global variables available during test invocation."
    )
    clickhouse_event = serializers.DictField(
        write_only=True, required=False, help_text="Mock ClickHouse event data to test the function with."
    )
    mock_async_functions = serializers.BooleanField(
        default=True,
        write_only=True,
        help_text="When true (default), async functions like fetch() are simulated.",
    )
    status = serializers.CharField(read_only=True, help_text="Invocation result status.")
    logs = serializers.ListField(read_only=True, help_text="Execution logs from the test invocation.")
    invocation_id = serializers.CharField(
        required=False, allow_null=True, help_text="Optional invocation ID for correlation."
    )


class HogFunctionRevisionBasicSerializer(serializers.ModelSerializer):
    # allow_null: the first tracked write bootstraps a snapshot of the pre-existing live config,
    # which has no author.
    created_by = UserBasicSerializer(read_only=True, allow_null=True)

    class Meta:
        model = HogFunctionRevision
        fields = ["version", "created_at", "created_by"]
        read_only_fields = fields


class HogFunctionRevisionSerializer(HogFunctionRevisionBasicSerializer):
    class Meta(HogFunctionRevisionBasicSerializer.Meta):
        fields = [*HogFunctionRevisionBasicSerializer.Meta.fields, "content"]
        read_only_fields = fields

    def to_representation(self, instance: HogFunctionRevision) -> dict:
        data = super().to_representation(instance)
        data["content"] = mask_config_secrets(data["content"])
        return data


class HogFunctionRevisionRestoreRequestSerializer(serializers.Serializer):
    overwrite = serializers.BooleanField(
        default=False,
        help_text=(
            "Replace the open staged draft with this revision's config. Without it, restoring while a "
            "draft is open returns 409."
        ),
    )
    expected_draft_updated_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "The draft_updated_at of the staged draft this overwrite was confirmed against. If a draft "
            "exists with a different stamp (it was staged or edited since the confirmation was shown), "
            "the restore returns 409 instead of overwriting it. Omit to overwrite unconditionally."
        ),
    )


@extend_schema_field({"oneOf": [{"type": "string"}, {"type": "object", "additionalProperties": {"type": "string"}}]})
class EnteredSecretValueField(serializers.Field):
    def to_internal_value(self, data: Any) -> Any:
        if isinstance(data, str) or (isinstance(data, dict) and all(isinstance(v, str) for v in data.values())):
            return data
        raise serializers.ValidationError("Enter a string, or an object of strings for a dictionary secret.")

    def to_representation(self, value: Any) -> Any:
        return value


class HogFunctionPublishSecretInputSerializer(serializers.Serializer):
    value = EnteredSecretValueField(
        help_text="The secret's value: a string, or an object of string entries for a dictionary secret."
    )


class HogFunctionPublishRequestSerializer(serializers.Serializer):
    confirm = serializers.BooleanField(
        default=False,
        help_text=(
            "False (default) previews the publish: returns which config fields would change without "
            "changing anything. True applies the staged draft to the live function."
        ),
    )
    confirm_token = serializers.CharField(
        required=False,
        help_text=(
            "From the preview response, and required when confirm=true on an enabled function. Expires "
            "after 15 minutes, and any edit to the draft or the live config invalidates it (409), so you "
            "always publish the exact draft you previewed."
        ),
    )
    inputs = serializers.DictField(
        child=HogFunctionPublishSecretInputSerializer(),
        required=False,
        help_text=(
            "Secret inputs entered again, keyed by input key, sent with confirm=true. Use it when publishing "
            "returned code secret_reentry_required: the staged config changes the code, inputs or mappings of "
            "a function with a stored secret, so every stored secret it names has to be entered to go live. "
            "Only secrets the draft already holds are accepted, each with a non-empty value."
        ),
    )


class HogFunctionPublishResponseSerializer(serializers.Serializer):
    published = serializers.BooleanField(help_text="Whether the draft was applied to the live function.")
    draft_updated_at = serializers.DateTimeField(
        allow_null=True,
        help_text="The staged draft's timestamp, for reference; publishing is confirmed via confirm_token.",
    )
    confirm_token = serializers.CharField(
        allow_null=True,
        help_text="Echo this back with confirm=true to publish the previewed draft. Only set on previews.",
    )
    changed_fields = serializers.ListField(
        child=serializers.CharField(),
        allow_null=True,
        help_text=(
            "Config fields publishing would change (hog, inputs_schema, inputs, filters, mappings, masking). "
            "Only set on previews."
        ),
    )
    function = HogFunctionSerializer(
        required=False,
        allow_null=True,
        help_text="The function after publishing (only set when published=true).",
    )


class HogFunctionRearrangeSerializer(serializers.Serializer):
    orders = serializers.DictField(
        child=serializers.IntegerField(min_value=0, max_value=MAX_EXECUTION_ORDER),
        help_text=f"Map of hog function UUIDs to their new execution_order values, from 0 to {MAX_EXECUTION_ORDER}.",
    )

    def validate_orders(self, orders: dict[str, int]) -> dict[str, int]:
        # Keys are compared against str(HogFunction.id) later, so they must be in canonical UUID form.
        normalized: dict[str, int] = {}
        for function_id, order in orders.items():
            try:
                canonical_id = str(UUID(function_id))
            except ValueError:
                raise serializers.ValidationError(f"'{function_id}' is not a valid hog function UUID.")
            if canonical_id in normalized:
                raise serializers.ValidationError(
                    f"Hog function '{canonical_id}' is listed more than once. List each function once."
                )
            normalized[canonical_id] = order
        return normalized


class HogFunctionMaskedSecretSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="ID of the hog function.")
    name = serializers.CharField(help_text="Name of the hog function.")
    type = serializers.CharField(help_text="Hog function type, for example 'destination'.")
    enabled = serializers.BooleanField(help_text="Whether the hog function is enabled.")
    input_keys = serializers.ListField(
        child=serializers.CharField(),
        help_text="Keys of the live secret inputs to enter again. Only keys are returned, never values.",
    )
    draft_input_keys = serializers.ListField(
        child=serializers.CharField(),
        help_text="Keys of the staged draft's secret inputs to enter again. Only keys are returned.",
    )


class CommaSeparatedListFilter(BaseInFilter, CharFilter):
    pass


class HogFunctionFilterSet(FilterSet):
    type = CommaSeparatedListFilter(field_name="type", lookup_expr="in")

    class Meta:
        model = HogFunction
        fields = ["type", "enabled", "id", "created_by", "created_at", "updated_at"]


@extend_schema(tags=["hog_functions"], extensions={"x-product": "cdp"})
class HogFunctionViewSet(
    TeamAndOrgViewSetMixin,
    LogEntryMixin,
    AppMetricsMixin,
    ForbidDestroyModel,
    viewsets.ModelViewSet,
):
    scope_object = "hog_function"
    permission_classes = [CDPPropertyAccessPermission]
    scope_object_read_actions = [
        "list",
        "retrieve",
        "logs",
        "metrics",
        "metrics_totals",
        "revisions",
        "revision_detail",
        "masked_secrets",
    ]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "invocations",
        "rearrange",
        "rerun",
        "publish",
        "discard_draft",
        "restore_revision",
    ]
    queryset = HogFunction.objects.all()
    filter_backends = [DjangoFilterBackend]
    filterset_class = HogFunctionFilterSet
    log_source = "hog_function"
    app_source = "hog_function"

    def _editable_alert_scopes(self) -> list[tuple[str, ...]]:
        """The scope objects of each product that owns an alert event this request's destination follows,
        when the request writes to it. A destination on several products' events needs every product's."""
        # The draft actions (restore_revision, then publish) and rerun also change or replay what the
        # destination delivers, so every write action needs the scope.
        hog_function_id = self.kwargs.get("pk")
        if self.action not in self.scope_object_write_actions or not hog_function_id:
            return []
        if not hasattr(self, "_cached_editable_alert_scopes"):
            scopes = {
                generic_api_editable_alert_scopes(event_filter.get("id"))
                for event_filter in self._stored_filters(str(hog_function_id)).get("events") or []
                if isinstance(event_filter, dict)
            }
            scopes.discard(())
            self._cached_editable_alert_scopes = sorted(scopes)
        return self._cached_editable_alert_scopes

    def _stored_filters(self, hog_function_id: str) -> dict:
        if not hasattr(self, "_cached_stored_filters"):
            try:
                filters = (
                    HogFunction.objects.filter(team_id=self.team_id, id=hog_function_id)
                    .values_list("filters", flat=True)
                    .first()
                )
            except (ValueError, DjangoValidationError):
                filters = None
            self._cached_stored_filters = filters or {}
        return self._cached_stored_filters

    def _alert_destination_edit_refusal(self, request: Request) -> Optional[str]:
        """Why the product that owns this request's alert destination refuses the edit, by its own per-alert
        checks, or None. The alert is the one the stored filters pin, which an edit cannot change."""
        hog_function_id = self.kwargs.get("pk")
        if self.action not in self.scope_object_write_actions or not hog_function_id:
            return None
        filters = self._stored_filters(str(hog_function_id))
        gates = {
            gate
            for event_filter in filters.get("events") or []
            if isinstance(event_filter, dict) and (gate := alert_destination_edit_gate(event_filter.get("id")))
        }
        if not gates:
            return None
        alert_ids: list[str] = []
        for property_filter in filters.get("properties") or []:
            if isinstance(property_filter, dict) and property_filter.get("key") == "alert_id":
                value = property_filter.get("value")
                alert_ids += [str(item) for item in value] if isinstance(value, list) else [str(value)]
        key_scopes = get_authenticator_scopes(request.successful_authenticator)
        for gate in gates:
            refusal = gate(
                team_id=self.team_id, alert_ids=alert_ids, user_id=cast(User, request.user).id, key_scopes=key_scopes
            )
            if refusal:
                return refusal
        return None

    def _internal_event_read_scopes(self, request: Request) -> list[str]:
        """Scope objects of the product data this request lets the destination send or show."""
        if self.action not in self.scope_object_write_actions and self.action not in PAYLOAD_HISTORY_ACTIONS:
            return []
        if not hasattr(self, "_cached_internal_event_read_scopes"):
            hog_function_id = self.kwargs.get("pk")
            event_ids = self._stored_event_ids(str(hog_function_id)) if hog_function_id else set()
            data = getattr(request, "data", None)
            event_ids |= _event_ids(data.get("filters") if isinstance(data, dict) else None)
            scopes = {internal_event_read_scope(event_id) for event_id in event_ids}
            self._cached_internal_event_read_scopes = sorted(scope for scope in scopes if scope)
        return self._cached_internal_event_read_scopes

    def _stored_event_ids(self, hog_function_id: str) -> set[str]:
        """Events in the live config, plus the draft a publish promotes, the revision a restore copies,
        or any revision for the actions that work on past payloads."""
        try:
            row = (
                HogFunction.objects.filter(team_id=self.team_id, id=hog_function_id).values("filters", "draft").first()
            )
        except (ValueError, DjangoValidationError):
            return set()
        if row is None:
            return set()
        event_ids = _event_ids(row["filters"])
        if self.action == "publish":
            event_ids |= _event_ids((row["draft"] or {}).get("filters"))
        if self.action != "restore_revision" and self.action not in PAYLOAD_HISTORY_ACTIONS:
            return event_ids
        revisions = HogFunctionRevision.objects.for_team(self.team_id).filter(hog_function_id=hog_function_id)
        if self.action == "restore_revision":
            version = self.kwargs.get("version")
            content = (
                revisions.filter(version=int(version)).values_list("content", flat=True).first() if version else None
            )
            event_ids |= _event_ids((content or {}).get("filters"))
        else:
            event_ids |= {
                event_id
                for event_id in INTERNAL_EVENT_READ_SCOPES
                if revisions.filter(content__filters__events__contains=[{"id": event_id}]).exists()
            }
        return event_ids

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        for alert_scope in sorted({scope for scopes in self._editable_alert_scopes() for scope in scopes}):
            if not authorization.check(
                resource=Resource(type=ResourceType(alert_scope), project_id=self.team_id),
                action=Action.EDIT,
            ):
                raise PermissionDenied(f"Editing this alert destination requires {alert_scope} write access.")
        if refusal := self._alert_destination_edit_refusal(request):
            raise PermissionDenied(refusal)
        for read_scope in self._internal_event_read_scopes(request):
            if not authorization.check(
                resource=Resource(type=ResourceType(read_scope), project_id=self.team_id),
                action=Action.VIEW,
            ):
                raise PermissionDenied(
                    f"This destination handles {read_scope} data, so it requires {read_scope} read access."
                )

    def dangerously_get_required_scopes(self, request, view) -> Optional[list[str]]:
        # Reading a deleted function's history needs write access, as an undelete does.
        deleted_history_read = self.action in REVISION_READ_ACTIONS and self._target_is_deleted()
        writes = self.action in self.scope_object_write_actions or deleted_history_read
        required_scopes = ["hog_function:write" if writes else "hog_function:read"]
        # A managed alert destination is also gated by the write scopes of every product that owns one
        # of its events, so a token that cannot configure the alert cannot redirect its notifications either.
        required_scopes += sorted({f"{scope}:write" for scopes in self._editable_alert_scopes() for scope in scopes})
        # A destination on an internal event that carries product data can send or show that data.
        required_scopes += [f"{scope}:read" for scope in self._internal_event_read_scopes(request)]
        # Rerun re-executes stored invocations — it replays up to 30 days of
        # persisted event/person/group data through the current (possibly
        # reconfigured) function. A `hog_function:write`-only token could use
        # that to route historical data it can't otherwise read to a destination
        # it controls, so gate rerun on person:read + group:read on top of write
        # — the same data-read scopes the invocation-inspection paths require.
        # (`hog_function:read` would be a no-op since :write already satisfies it.)
        if self.action == "rerun":
            required_scopes += ["person:read", "group:read"]
        if deleted_history_read:
            return required_scopes
        return required_scopes if len(required_scopes) > 1 else None

    def _target_is_deleted(self) -> bool:
        """False when scopes resolve without a URL, as OpenAPI generation does."""
        pk = self.kwargs.get("pk")
        if pk is None:
            return False
        try:
            return HogFunction.objects.filter(team_id=self.team_id, pk=pk, deleted=True).exists()
        except (ValueError, DjangoValidationError):
            return False

    def get_serializer_class(self) -> type[BaseSerializer]:
        if self.action == "list":
            # Use full serializer (including inputs, mappings, etc.) when ?full=true
            if self.request.GET.get("full") == "true":
                return HogFunctionSerializer
            return HogFunctionMinimalSerializer
        return HogFunctionSerializer

    @tracer.start_as_current_span("HogFunctionViewSet.list")
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        response = super().list(request, *args, **kwargs)
        if request.query_params.get("search"):
            data = response.data if isinstance(response.data, dict) else {}
            results_len = data.get("count", len(data.get("results", [])))
            span = trace.get_current_span()
            span.set_attribute("hog_function.search.result_count", results_len)
            span.set_attribute("hog_function.search.empty", results_len == 0)
        return response

    def get_serializer(self, *args: Any, **kwargs: Any) -> BaseSerializer:
        if self.action == "list" and args and isinstance(args[0], list):
            self._attach_templates_without_fk(args[0])
        if self.action in ("update", "partial_update") and args and self._should_route_to_draft(args[0]):
            # A staged edit is checked against the live config here and again, against its staged
            # secrets, when the draft is published.
            kwargs["context"] = {**self.get_serializer_context(), "stages_draft": True}
        return super().get_serializer(*args, **kwargs)

    @staticmethod
    def _attach_templates_without_fk(functions: Sequence[HogFunction]) -> None:
        # Set in memory only, so HogFunction.template skips its per-row get_template fallback.
        by_template_id: dict[str, list[HogFunction]] = defaultdict(list)
        for fn in functions:
            if fn.hog_function_template_id is None and fn.template_id:
                by_template_id[fn.template_id].append(fn)
        if not by_template_id:
            return
        for template_id, template in HogFunctionTemplate.get_latest_templates(by_template_id).items():
            for fn in by_template_id[template_id]:
                fn.hog_function_template = template

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        response = Response(self.get_serializer(instance).data)
        if get_event_source(request) == EventSource.TERRAFORM:
            try:
                instance.record_terraform_read()
            except Exception as e:
                capture_exception(e)
        return response

    @staticmethod
    @tracer.start_as_current_span("HogFunctionViewSet._apply_search")
    def _apply_search(queryset: QuerySet, search: str) -> QuerySet:
        return apply_trigram_search(
            queryset,
            search,
            span_prefix="hog_function.search",
            fields=(NAME_FIELD, DESCRIPTION_FIELD),
            tiebreakers=("name",),
        )

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        queryset = queryset.exclude(type=HogFunctionType.WAREHOUSE_SOURCE_WEBHOOK.value)

        undeleting = self.action == "partial_update" and self.request.data.get("deleted") is False
        if not undeleting and self.action not in REVISION_READ_ACTIONS:
            queryset = queryset.filter(deleted=False)

        if self.action == "list":
            queryset = queryset.select_related("created_by", "hog_function_template")
            search = self.request.GET.get("search")
            if search:
                if len(search) > MAX_SEARCH_LENGTH:
                    raise serializers.ValidationError(
                        {"search": f"Search query must be {MAX_SEARCH_LENGTH} characters or fewer."}
                    )
                queryset = self._apply_search(queryset, search)
            else:
                queryset = queryset.order_by("execution_order", "-updated_at")

        final_filter_groups = []

        if self.request.GET.get("filter_groups"):
            try:
                filter_groups = json.loads(self.request.GET["filter_groups"])
                if not isinstance(filter_groups, list):
                    raise ValueError("filter_groups must be a list")

                for filter_group in filter_groups:
                    final_filter_groups.append(filter_group)

            except (ValueError, KeyError, TypeError):
                raise exceptions.ValidationError({"filter_groups": "Invalid filter_groups"})

        if self.request.GET.get("filters"):
            try:
                filters = json.loads(self.request.GET["filters"])
                final_filter_groups.append(filters)
            except (ValueError, KeyError, TypeError):
                raise exceptions.ValidationError({"filters": "Invalid filters"})

        if final_filter_groups:
            combined_q = Q()

            for filter_group in final_filter_groups:
                if filter_group:
                    combined_q |= Q(filters__contains=filter_group)

            queryset = queryset.filter(combined_q)

        return queryset

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        return drop_similar_when_exact_exists(super().filter_queryset(queryset))

    @action(detail=False, methods=["GET"])
    def icons(self, request: Request, *args, **kwargs):
        query = request.GET.get("query")
        if not query:
            return Response([])

        icons = CDPIconsService().list_icons(
            query, icon_url_base="/api/projects/@current/hog_functions/icon/?id=", team_id=self.team_id
        )

        return Response(icons)

    @action(detail=False, methods=["GET"])
    def icon(self, request: Request, *args, **kwargs):
        id = request.GET.get("id")
        if not id:
            raise serializers.ValidationError("id is required")

        icon_service = CDPIconsService()

        return icon_service.get_icon_http_response(id, team_id=self.team_id)

    @extend_schema(
        operation_id="hog_functions_masked_secrets_retrieve",
        responses=HogFunctionMaskedSecretSerializer(many=True),
    )
    @action(detail=False, methods=["GET"], pagination_class=None, filter_backends=[])
    def masked_secrets(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """
        Hog functions storing the secret mask in place of a real credential.

        Such a function authenticates against nothing and fails every send. The original value
        cannot be restored from our side, so each listed input has to be entered again.
        """
        affected = []
        # Access filtering runs only for the `list` action, and a detail route relies on object
        # permissions instead - a collection action like this one gets neither. Without this a
        # member restricted to some functions would learn which of the others hold a broken
        # credential, and under which input keys.
        accessible = filter_queryset(
            self.get_queryset(), resource=Resource(type=ResourceType.HOG_FUNCTION, project_id=self.team_id)
        )
        # Only the columns the scan reads: the rest include large text/JSON fields (hog, bytecode,
        # transpiled, draft, ...) that would be transferred and deserialized for every row for nothing.
        scan = accessible.only("id", "name", "type", "enabled", "encrypted_inputs", "draft_encrypted_inputs")
        for hog_function in scan.order_by("-updated_at").iterator(chunk_size=100):
            input_keys = masked_secret_input_keys(hog_function.encrypted_inputs)
            draft_input_keys = masked_secret_input_keys(hog_function.draft_encrypted_inputs)
            if not input_keys and not draft_input_keys:
                continue
            affected.append(
                {
                    "id": hog_function.id,
                    "name": hog_function.name or "",
                    "type": hog_function.type or "",
                    "enabled": hog_function.enabled,
                    "input_keys": input_keys,
                    "draft_input_keys": draft_input_keys,
                }
            )

        return Response(HogFunctionMaskedSecretSerializer(affected, many=True).data)

    def _draft_test_configuration(self, hog_function: Optional[HogFunction]) -> dict:
        """The staged draft as a test-invocable configuration: live config with the draft's content
        fields on top. Secrets stay as `{"secret": true}` markers, which validation recovers from the
        staged encrypted inputs first and the live ones second. A marker is not a typed secret, so the
        re-entry check counts only what a draft edit entered."""
        if hog_function is None or not hog_function.draft:
            raise exceptions.ValidationError({"use_draft": "This function has no staged draft to test."})

        serialized = self.get_serializer(hog_function).data
        draft = serialized.get("draft") or {}
        return {**serialized, **{field: draft[field] for field in DRAFT_CONTENT_FIELDS if field in draft}}

    @extend_schema(
        request=HogFunctionInvocationSerializer,
        responses={200: HogFunctionInvocationSerializer},
    )
    @action(detail=True, methods=["POST"])
    def invocations(self, request: Request, *args, **kwargs) -> Response:
        try:
            hog_function = self.get_object()
        except Exception:
            hog_function = None

        data = request.data
        tests_saved_config = False
        if data.get("use_draft"):
            data = {**data, "configuration": self._draft_test_configuration(hog_function)}
        elif "configuration" not in data:
            if hog_function is None:
                raise exceptions.ValidationError({"configuration": "Required to test an unsaved function."})
            data = {**data, "configuration": self.get_serializer(hog_function).data}
            tests_saved_config = True

        serializer = HogFunctionInvocationSerializer(
            data=data,
            context={
                **self.get_serializer_context(),
                "instance": hog_function,
                "use_draft": bool(data.get("use_draft")),
            },
        )
        if not serializer.is_valid():
            _raise_secret_reentry(serializer.errors)
            raise exceptions.ValidationError(serializer.errors)

        configuration = serializer.validated_data["configuration"]
        # Remove the team from the config
        configuration.pop("team")

        mock_async_functions = serializer.validated_data["mock_async_functions"]
        # Native and Segment destinations ignore the mock, so a mocked test of the saved config would deliver.
        if (
            tests_saved_config
            and mock_async_functions
            and sends_real_requests(configuration, mock_async_functions=True)
        ):
            raise exceptions.ValidationError(
                {
                    "mock_async_functions": "This destination sends real requests even in a mocked test. "
                    "Set mock_async_functions to false to send them."
                }
            )
        test_run_row = None
        if sends_real_requests(configuration, mock_async_functions=mock_async_functions):
            # The row is written before the worker call, so a test that then fails is still recorded.
            # Without `strict`, production drops a failed write and the test still sends real requests.
            test_run_row = log_activity(
                strict=True,
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
                item_id=str(hog_function.id) if hog_function else None,
                scope="HogFunction",
                activity="tested",
                detail=Detail(
                    name=configuration.get("name") or (hog_function.name if hog_function else None),
                    type=humanize_hog_function_type(configuration.get("type")),
                    context=destination_test_run_context(
                        configuration, stored=hog_function, mock_async_functions=mock_async_functions
                    ),
                ),
            )

        if hog_function:
            # The worker lays this configuration over the function it reads when the test runs, which a save can
            # change after validation. The code and mappings the secrets were checked against go along with them.
            for field in ("hog", "bytecode", "transpiled", "mappings"):
                configuration.setdefault(field, getattr(hog_function, field))
        # The worker lays the function's stored secrets over the tested inputs. Sending the secrets that
        # passed validation in their place means a test sends an entered secret, never the stored one.
        configuration["encrypted_inputs"] = split_content_secrets(dict(configuration))
        serializer.validated_data["configuration"] = {
            **_in_jsonb_key_order(configuration),
            # Secrets are stored as encrypted JSON text, which keeps the order they were written in.
            "encrypted_inputs": configuration["encrypted_inputs"],
        }
        res = create_hog_invocation_test(
            team_id=self.team_id,
            hog_function_id=str(hog_function.id) if hog_function else "new",
            payload=serializer.validated_data,
        )
        record_test_run_request_origins(
            test_run_row,
            res,
            secret_inputs=[hog_function.encrypted_inputs, hog_function.draft_encrypted_inputs]
            if hog_function
            else None,
        )

        if res.status_code != 200:
            # The worker's own message is the only description of the failure. Dropping it leaves the
            # caller with a bare status code and nothing to act on.
            return Response({"status": "error", "errors": _worker_error_messages(res)}, status=res.status_code)

        return Response(without_request_origins(res.json()))

    @extend_schema(
        request=HogInvocationRerunRequestSerializer,
        responses={200: HogInvocationRerunResponseSerializer, 400: HogInvocationRerunResponseSerializer},
    )
    @action(detail=True, methods=["POST"])
    def rerun(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """
        Rerun past invocations of this hog function from their stored payloads.

        The CDP worker reads matching rows from the `hog_invocation_results`
        ClickHouse table, rehydrates the invocation from the stored
        `invocation_globals`, and re-enqueues onto cyclotron. Each rerun
        run reuses the original `invocation_id` with `is_retry=1` set on the
        new lifecycle row so the UI can surface that it was a rerun.

        Only types a cyclotron worker executes (`TYPES_THAT_CAN_RERUN`) can be
        rerun: rerun re-enqueues onto the cyclotron hog queue, and other types
        run elsewhere (source webhooks inline in the cdp-api HTTP handler,
        transformations during ingestion, `site_*` transpiled to client-side
        JS). A re-enqueued invocation of one of those would never drain and
        wedges the partition, so a rerun of a non-rerunnable type is rejected
        with a 400 here. A disabled function is rejected the same way: the
        worker skips its invocations, so the rerun could never execute.

        Because rerun replays historical event/person/group data, it requires
        `person:read` and `group:read` on top of `hog_function:write`.
        """
        hog_function = self.get_object()

        if hog_function.type not in TYPES_THAT_CAN_RERUN:
            return Response(
                {
                    "queued_count": 0,
                    "skipped_count": 0,
                    "detail": f"Re-runs aren't supported for '{hog_function.type}' functions.",
                },
                status=400,
            )

        # The worker skips invocations of disabled functions, so an enqueued re-run could never execute.
        if not hog_function.enabled:
            raise serializers.ValidationError("This function is disabled. Enable it to re-run invocations.")

        serializer = HogInvocationRerunRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # `serializer.data` runs `to_representation`, which converts the
        # `DateTimeField`s on `filter.window_start` / `filter.window_end` to
        # ISO-8601 strings — `requests.post(json=...)` can't serialize raw
        # `datetime` objects, so passing `validated_data` would 500 every
        # filter-mode rerun before the request even left Django.
        res = rerun_hog_invocations(
            team_id=self.team_id,
            function_kind="hog_function",
            function_id=str(hog_function.id),
            payload=serializer.data,
        )

        if res.status_code != 200:
            return Response(
                {"queued_count": 0, "skipped_count": 0, "detail": res.text},
                status=res.status_code,
            )

        return Response(res.json())

    def perform_create(self, serializer):
        # base_updated_at is an update-only concurrency guard; there is nothing to race on a create.
        serializer.validated_data.pop("base_updated_at", None)
        # An agent-created destination starts disabled: create, test, then enable in a separate call
        # once the config looks right. Scoped like the draft cycle — other types (e.g. the alert
        # recipe's internal_destination) create as sent, and a null type behaves as a destination
        # everywhere else in this file.
        if (
            serializer.validated_data.get("enabled")
            and (serializer.validated_data.get("type") or HogFunctionType.DESTINATION) == HogFunctionType.DESTINATION
            and self._is_agent_request(self.request)
        ):
            serializer.validated_data["enabled"] = False
        serializer.save()
        # No transaction with the save, because its post_save signal tells the workers to reload at once.
        # A config edit that lands first writes revision 1 itself, so this must not fail on a duplicate.
        HogFunctionRevision.objects.get_or_create(
            team_id=self.team_id,
            hog_function=serializer.instance,
            version=serializer.instance.version,
            defaults={
                "content": snapshot_hog_function_content(serializer.instance),
                "created_by": self.request.user if self.request.user.is_authenticated else None,
            },
        )
        log_activity_from_viewset(
            self,
            serializer.instance,
            name=serializer.instance.name,
            detail_type=humanize_hog_function_type(serializer.instance.type),
        )

    @staticmethod
    def _is_agent_request(request: Request) -> bool:
        return get_event_source(request) in AGENT_EVENT_SOURCES

    def _sent_content_fields(self) -> set[str]:
        # The config fields the caller actually asked to change. `to_internal_value` re-injects
        # inputs/inputs_schema/filters from the instance on every payload, so validated_data can't
        # tell us this — and trusting it would let a hog-only edit overwrite already-staged inputs
        # with the live ones.
        return set(self.request.data.keys()) & set(DRAFT_CONTENT_FIELDS)

    def _will_route_update_to_draft(self, instance: Any) -> bool:
        if self.action not in ("update", "partial_update"):
            return False
        if not self._is_agent_request(self.request):
            return False
        if not isinstance(instance, HogFunction) or not instance.enabled:
            return False
        if instance.type != HogFunctionType.DESTINATION:
            return False
        return bool(self._sent_content_fields())

    def _should_route_to_draft(self, instance: Any) -> bool:
        # Guardrail for agent callers (MCP and the surfaces that wrap it; the web builder and raw API
        # keys are unaffected). An agent editing a destination that is running right now stages a
        # draft for a human to publish instead of changing what workers execute on the spot.
        # Destinations only for now: transformations add execution-order semantics, site_* types add
        # transpiled-JS concerns, and internal_destination rows are written by other products' code
        # rather than by agents.
        return self._will_route_update_to_draft(instance)

    def _write_draft(
        self,
        instance: HogFunction,
        locked: HogFunction,
        serializer: HogFunctionSerializer,
        validated_content: dict,
        validated_against: HogFunction,
    ) -> None:
        # The draft is always a full config snapshot (live config as the base, staged draft on top,
        # this edit's validated fields last) so publish is a plain copy with no merge logic.
        # validated_content is passed in because the caller's metadata save clears validated_data.
        sent = self._sent_content_fields()
        previous = {**snapshot_hog_function_content(locked), **(locked.draft or {})}
        draft = dict(previous)
        for field in sent:
            if field in validated_content:
                draft[field] = validated_content[field]

        recovered = split_content_secrets(draft)
        staged = locked.draft_encrypted_inputs or {}
        if "inputs" in sent:
            # A secret this edit did not send keeps its staged value, so the edit does not revert it to
            # the live one. Keys the draft no longer declares secret drop out entirely.
            supplied = supplied_input_keys(serializer.requested_inputs)
            seen = {**snapshot_hog_function_content(validated_against), **(validated_against.draft or {})}
            # A secret typed for a draft that another edit changed before this one took the lock was typed
            # for content its editor never saw.
            seen_secrets = validated_against.draft_encrypted_inputs or {}
            stale = _draft_guarded_content(seen, staged) != _draft_guarded_content(previous, staged) or any(
                _secret_json(_without_entered_mark(seen_secrets.get(key)))
                != _secret_json(_without_entered_mark(staged.get(key)))
                for key in seen_secrets.keys() | staged.keys()
            )
            entered = set() if stale else entered_secret_input_keys(serializer.requested_inputs)
            # Each secret this edit writes is marked with whether it was typed. A secret typed again unchanged
            # stores the same value, and a secret recovered from live can differ from live after a rotation, so
            # the value alone cannot tell publish which secrets someone entered.
            draft_secrets = {
                key: {**value, STAGED_SECRET_ENTERED: key in entered}
                if isinstance(value, dict) and (key in supplied or key not in staged)
                else value
                if key in supplied or key not in staged
                else staged[key]
                for key, value in recovered.items()
            }
        else:
            # This edit didn't touch inputs, so whatever is already staged still applies — and with
            # nothing staged, publish recovers the live secrets.
            entered = set()
            draft_secrets = staged

        live_secrets = locked.encrypted_inputs or {}
        secret_changed = any(
            _secret_json(_without_entered_mark(draft_secrets.get(key)))
            != _secret_json(_without_entered_mark(staged.get(key, live_secrets.get(key))))
            for key in draft_secrets.keys() | staged.keys()
        )
        if secret_changed or _draft_guarded_content(previous, draft_secrets) != _draft_guarded_content(
            draft, draft_secrets
        ):
            # An earlier draft edit's entered secret was entered for the code and secrets that edit saw.
            draft_secrets = {
                key: {**value, STAGED_SECRET_ENTERED: False}
                if isinstance(value, dict) and key not in entered
                else value
                for key, value in draft_secrets.items()
            }

        instance.draft = draft
        instance.draft_updated_at = timezone.now()
        instance.draft_encrypted_inputs = draft_secrets or None
        instance.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs"])

    def _record_revision(self, instance: HogFunction, before: HogFunction, before_content: dict) -> None:
        """Version and snapshot a live config change. Runs right after the write it describes, in the
        same transaction. Comparing two *persisted* snapshots, rather than validated_data against the
        stored row, keeps a partial payload from reading as a config change; comparing them without
        derived values keeps a background bytecode recompile from reading as one either."""
        after_content = snapshot_hog_function_content(instance)
        if comparable_content(after_content) == comparable_content(before_content):
            return

        instance.version = (before.version or 0) + 1
        # queryset.update() rather than instance.save(): the bump must not fire a second worker
        # reload for a config push that already happened, and workers never read `version`.
        # nosemgrep: idor-lookup-without-team (ID from already team-scoped instance)
        HogFunction.objects.filter(pk=instance.pk).update(version=instance.version)

        # On the first tracked write, also snapshot the outgoing config so the state before any
        # tracked change is always available to roll back to (there's no backfill).
        if not HogFunctionRevision.objects.filter(hog_function=instance).exists():
            HogFunctionRevision.objects.create(
                team_id=self.team_id,
                hog_function=instance,
                version=before.version or 0,
                content=before_content,
                created_by=None,
            )
        HogFunctionRevision.objects.create(
            team_id=self.team_id,
            hog_function=instance,
            version=instance.version,
            content=after_content,
            created_by=self.request.user if self.request.user.is_authenticated else None,
        )

    def perform_update(self, serializer):
        instance_id = serializer.instance.id
        # Decided once in `get_serializer`, so validation and the write agree on whether this edit stages.
        route_to_draft = bool(serializer.context.get("stages_draft"))

        # Enabling with a draft open would turn on the live config while the reviewed one sits
        # unpublished. Make the caller resolve the draft first rather than picking for them.
        # Checked on the validated value: BooleanField coerces "true"/"True", and the raw payload
        # wouldn't catch those.
        if (
            serializer.validated_data.get("enabled") is True
            and isinstance(serializer.instance, HogFunction)
            and serializer.instance.draft
            and not serializer.instance.enabled
        ):
            raise exceptions.ValidationError({"enabled": ENABLE_WITH_OPEN_DRAFT_MESSAGE})

        # Optimistic concurrency, same contract as workflows: a client may send the updated_at (or
        # draft_updated_at) it last loaded as `base_updated_at`. If the stored side is strictly newer,
        # another channel wrote in between: 409 rather than silently clobbering. Omitting it keeps
        # last-writer-wins. Popped so it never reaches the model save.
        base_updated_at = serializer.validated_data.pop("base_updated_at", None)

        with transaction.atomic():
            try:
                # nosemgrep: idor-lookup-without-team (ID from already team-scoped instance; locked for the save)
                locked = HogFunction.objects.select_for_update().get(pk=instance_id)
                # nosemgrep: idor-lookup-without-team (re-fetch of already-authorized instance for activity logging)
                before_update = HogFunction.objects.get(pk=instance_id)
            except HogFunction.DoesNotExist:
                locked = None
                before_update = None

            # The serializer saves the instance it loaded before this lock. A delete that committed in
            # between, such as a queryset update that retires an alert's destinations, would be undone
            # by that save writing `deleted=False` back, so only an explicit undelete may proceed.
            if locked is not None and locked.deleted and serializer.validated_data.get("deleted") is not False:
                raise exceptions.NotFound()

            route_to_draft = route_to_draft and locked is not None

            # Draft edits race against other draft edits, not against the live row (which they don't
            # touch), so the staleness baseline is the draft's own timestamp once a draft exists.
            guard_timestamp = locked.updated_at if locked else None
            if route_to_draft and locked and locked.draft_updated_at:
                guard_timestamp = locked.draft_updated_at
            if base_updated_at and guard_timestamp and guard_timestamp > base_updated_at:
                raise StaleHogFunctionUpdateError()
            if route_to_draft:
                assert locked is not None
                # Preserved before the metadata save clears validated_data below.
                validated_content = {
                    field: serializer.validated_data[field]
                    for field in DRAFT_CONTENT_FIELDS
                    if field in serializer.validated_data
                }
                # Metadata in the same payload still applies live. Config (and the bytecode compiled
                # from it) must not leak onto the live row — it belongs to the draft now.
                remaining = {
                    key: value
                    for key, value in serializer.validated_data.items()
                    if key not in DRAFT_CONTENT_FIELDS
                    and key not in _DERIVED_CONTENT_FIELDS
                    and key not in _INJECTED_UPDATE_FIELDS
                }
                # The save target is the locked row, never the request-start instance: a
                # ModelSerializer save writes every column, so saving the object fetched before
                # validation would write its stale config back over anything a concurrent live edit
                # committed in between. Metadata saves first — the full save would otherwise clobber
                # the draft columns _write_draft is about to fill with the locked row's pre-draft
                # values.
                validated_against = serializer.instance
                serializer.instance = locked
                if remaining:
                    serializer.validated_data.clear()
                    serializer.validated_data.update({**remaining, "team": self.team})
                    serializer.save()
                self._write_draft(locked, locked, serializer, validated_content, validated_against)
            else:
                before_content = snapshot_hog_function_content(locked) if locked else None
                serializer.save()
                if locked is not None and before_content is not None:
                    self._record_revision(serializer.instance, locked, before_content)

        log_activity_from_viewset(
            self,
            serializer.instance,
            activity="draft_updated" if route_to_draft else None,
            name=serializer.instance.name,
            previous=before_update,
            detail_type=humanize_hog_function_type(serializer.instance.type),
        )

    @extend_schema(request=HogFunctionPublishRequestSerializer, responses={200: HogFunctionPublishResponseSerializer})
    @action(detail=True, methods=["POST"])
    def publish(self, request: Request, *args, **kwargs) -> Response:
        # Promote the staged draft to the live config. Two-step by design: a call without confirm only
        # echoes what would change, so callers — especially agents — never publish blind.
        param_serializer = HogFunctionPublishRequestSerializer(data=request.data)
        param_serializer.is_valid(raise_exception=True)

        instance = self.get_object()
        if not instance.draft:
            raise exceptions.ValidationError("This function has no staged draft to publish.")

        if not param_serializer.validated_data["confirm"]:
            return Response(
                {
                    "published": False,
                    "draft_updated_at": instance.draft_updated_at,
                    "confirm_token": mint_publish_confirm_token(instance),
                    "changed_fields": draft_changed_fields(instance),
                    "function": None,
                }
            )

        # The flag lookup can make a network call, so it runs before the row lock is taken.
        enforces_secret_reentry = secret_reentry_enforced(self.team)
        with transaction.atomic():
            # nosemgrep: idor-lookup-without-team (re-fetch of already-authorized instance, locked for update)
            locked = HogFunction.objects.select_for_update().get(pk=instance.pk)
            if not locked.draft:
                raise exceptions.ValidationError("This function has no staged draft to publish.")
            # A disabled function processes nothing, so publishing into it can't misroute traffic and
            # doesn't need the preview receipt. The preview is still offered either way.
            if locked.enabled:
                previewed_value = self._unsign_publish_confirm_token(
                    param_serializer.validated_data.get("confirm_token")
                )
                if previewed_value != _publish_confirm_value(locked):
                    raise StaleHogFunctionUpdateError()

            # nosemgrep: idor-lookup-without-team (re-fetch of already-authorized instance for activity logging)
            before_update = HogFunction.objects.get(pk=instance.pk)
            before_content = snapshot_hog_function_content(before_update)

            # The draft's own staged secrets outrank the live ones while the draft is revalidated: the
            # serializer recovers secret inputs from `instance.encrypted_inputs`, and save() re-splits
            # whatever it recovered back into that column.
            live_secrets = locked.encrypted_inputs or {}
            locked.encrypted_inputs = {**live_secrets, **(locked.draft_encrypted_inputs or {})}
            # The draft goes back through the normal serializer so publish revalidates strictly and
            # recompiles bytecode — a stored blob is never trusted to be execution-ready.
            serializer = self.get_serializer(
                locked,
                data=_draft_with_entered_secrets(
                    locked.draft,
                    param_serializer.validated_data.get("inputs"),
                    locked.encrypted_inputs,
                ),
                partial=True,
                context={
                    **self.get_serializer_context(),
                    "live_encrypted_inputs": live_secrets,
                    "enforces_secret_reentry": enforces_secret_reentry,
                },
            )
            serializer.is_valid(raise_exception=True)
            serializer.save()
            self._record_revision(locked, before_update, before_content)

            locked.draft = None
            locked.draft_updated_at = None
            locked.draft_encrypted_inputs = None
            locked.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs"])

        log_activity_from_viewset(
            self,
            locked,
            activity="published",
            name=locked.name,
            previous=before_update,
            detail_type=humanize_hog_function_type(locked.type),
        )

        return Response(
            {
                "published": True,
                "draft_updated_at": None,
                "confirm_token": None,
                "changed_fields": None,
                "function": self.get_serializer(locked).data,
            }
        )

    @staticmethod
    def _unsign_publish_confirm_token(confirm_token: Optional[str]) -> str:
        if not confirm_token:
            raise exceptions.ValidationError(
                {
                    "confirm_token": (
                        "Required when confirming a publish. Call publish without confirm first to see "
                        "what would change and get a token."
                    )
                }
            )
        try:
            return TimestampSigner(salt=_PUBLISH_CONFIRM_SALT).unsign(
                confirm_token, max_age=PUBLISH_CONFIRM_TOKEN_MAX_AGE
            )
        except SignatureExpired:
            raise exceptions.ValidationError(
                {"confirm_token": "Expired. Preview the publish again to get a fresh token."}
            )
        except BadSignature:
            raise exceptions.ValidationError(
                {
                    "confirm_token": (
                        "Invalid. Call publish without confirm first to see what would change and get a token."
                    )
                }
            )

    @extend_schema(request=None, responses={200: HogFunctionSerializer})
    @action(detail=True, methods=["POST"])
    def discard_draft(self, request: Request, *args, **kwargs):
        # Throw away the staged draft. Idempotent: discarding when nothing is staged is a no-op.
        instance = self.get_object()
        with transaction.atomic():
            # nosemgrep: idor-lookup-without-team (re-fetch of already-authorized instance, locked for update)
            locked = HogFunction.objects.select_for_update().get(pk=instance.pk)
            # nosemgrep: idor-lookup-without-team (re-fetch of already-authorized instance for activity logging)
            before_update = HogFunction.objects.get(pk=instance.pk)
            had_draft = locked.draft is not None
            locked.draft = None
            locked.draft_updated_at = None
            locked.draft_encrypted_inputs = None
            locked.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs"])

        # The no-op case stays out of the audit trail: nothing was discarded.
        if had_draft:
            log_activity_from_viewset(
                self,
                locked,
                activity="draft_discarded",
                name=locked.name,
                previous=before_update,
                detail_type=humanize_hog_function_type(locked.type),
            )

        return Response(self.get_serializer(locked).data)

    @extend_schema(responses={200: HogFunctionRevisionBasicSerializer(many=True)})
    # filter_backends=[]: don't inherit the viewset's HogFunction filterset — its fields would be
    # advertised as query params in the generated contract but silently ignored here.
    @action(detail=True, methods=["GET"], filter_backends=[])
    def revisions(self, request: Request, *args, **kwargs):
        # Version history: one snapshot per live-config change, newest first. Config is fetched
        # per-version via the detail endpoint — the list stays light.
        instance = self.get_object()
        queryset = (
            HogFunctionRevision.objects.filter(hog_function=instance).order_by("-version").select_related("created_by")
        )
        page = self.paginate_queryset(queryset)
        return self.get_paginated_response(HogFunctionRevisionBasicSerializer(page, many=True).data)

    @extend_schema(
        parameters=[OpenApiParameter("version", int, OpenApiParameter.PATH, description="Function version to fetch.")],
        responses={200: HogFunctionRevisionSerializer},
        filters=False,
    )
    @action(detail=True, methods=["GET"], url_path=r"revisions/(?P<version>\d+)", filter_backends=[])
    def revision_detail(self, request: Request, version: Optional[str] = None, *args, **kwargs):
        instance = self.get_object()
        try:
            revision = HogFunctionRevision.objects.get(hog_function=instance, version=int(version or 0))
        except HogFunctionRevision.DoesNotExist:
            raise exceptions.NotFound("No such revision for this function.")
        return Response(HogFunctionRevisionSerializer(revision).data)

    @extend_schema(
        parameters=[
            OpenApiParameter("version", int, OpenApiParameter.PATH, description="Function version to restore.")
        ],
        request=HogFunctionRevisionRestoreRequestSerializer,
        responses={200: HogFunctionSerializer},
        filters=False,
    )
    @action(detail=True, methods=["POST"], url_path=r"revisions/(?P<version>\d+)/restore", filter_backends=[])
    def restore_revision(self, request: Request, version: Optional[str] = None, *args, **kwargs):
        # Rollback (or roll-forward) = copy the revision's config into the draft, then go through the
        # normal publish preview + confirm. Nothing here touches the live config, so a rollback is
        # reviewed like any other change.
        param_serializer = HogFunctionRevisionRestoreRequestSerializer(data=request.data)
        param_serializer.is_valid(raise_exception=True)

        instance = self.get_object()
        with transaction.atomic():
            # nosemgrep: idor-lookup-without-team (re-fetch of already-authorized instance, locked for update)
            locked = HogFunction.objects.select_for_update().get(pk=instance.pk)
            try:
                revision = HogFunctionRevision.objects.get(hog_function_id=locked.pk, version=int(version or 0))
            except HogFunctionRevision.DoesNotExist:
                raise exceptions.NotFound("No such revision for this function.")
            if locked.draft and not param_serializer.validated_data["overwrite"]:
                raise DraftExistsError()
            # The client confirms against the draft stamp it saw. A draft staged or edited after that
            # carries another stamp, and overwriting it would lose content that no revision holds.
            expected_draft_updated_at = param_serializer.validated_data.get("expected_draft_updated_at")
            if (
                locked.draft
                and expected_draft_updated_at is not None
                and locked.draft_updated_at != expected_draft_updated_at
            ):
                raise DraftChangedError()
            # nosemgrep: idor-lookup-without-team (re-fetch of already-authorized instance for activity logging)
            before_update = HogFunction.objects.get(pk=instance.pk)
            locked.draft = dict(revision.content)
            locked.draft_updated_at = timezone.now()
            # Revision snapshots carry no secrets, so the restored draft re-attaches from the live
            # encrypted inputs on the follow-up publish. Clearing also stops a prior draft's staged
            # secrets from bleeding into this one.
            locked.draft_encrypted_inputs = None
            locked.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs"])

        log_activity_from_viewset(
            self,
            locked,
            activity="revision_restored",
            name=locked.name,
            previous=before_update,
            detail_type=humanize_hog_function_type(locked.type),
        )

        return Response(self.get_serializer(locked).data)

    @extend_schema(
        request=HogFunctionRearrangeSerializer,
        responses={200: HogFunctionSerializer(many=True)},
        filters=False,
    )
    @action(methods=["PATCH"], detail=False, pagination_class=None)
    def rearrange(self, request: Request, *args, **kwargs) -> Response:
        """Update the execution order of multiple HogFunctions."""
        team = self.team
        rearrange_serializer = HogFunctionRearrangeSerializer(data=request.data)
        rearrange_serializer.is_valid(raise_exception=True)
        orders: dict[str, int] = rearrange_serializer.validated_data["orders"]

        if not orders:
            raise exceptions.ValidationError("No orders provided")

        with transaction.atomic():
            # Get all functions in a single query and validate them
            function_ids = list(orders.keys())
            functions = {
                str(f.id): f
                for f in HogFunction.objects.filter(
                    id__in=function_ids, team=team, type__in=TYPES_WITH_EXECUTION_ORDER, deleted=False
                )
            }

            # Validate all functions exist
            missing_ids = set(function_ids) - set(functions.keys())
            if missing_ids:
                raise exceptions.ValidationError(f"HogFunction with id {missing_ids.pop()} does not exist")

            # execution_order is scoped per type, so one rearrange request must stay within one type
            types = {f.type for f in functions.values()}
            if len(types) > 1:
                raise exceptions.ValidationError("Cannot rearrange functions of different types in one request")
            hog_type = types.pop()

            # Update orders and create activity logs
            from django.contrib.auth.models import AnonymousUser
            from django.utils import timezone

            current_time = timezone.now()
            user = None if isinstance(request.user, AnonymousUser) else request.user

            for function_id, function in functions.items():
                new_order = orders[function_id]
                old_order = function.execution_order

                if old_order != new_order:
                    function.execution_order = new_order
                    function.updated_at = current_time

                    log_activity(
                        organization_id=self.organization.id,
                        team_id=self.team_id,
                        user=user,
                        item_id=str(function.id),
                        was_impersonated=is_impersonated(request),
                        scope="HogFunction",
                        activity="updated",
                        detail=Detail(
                            name=function.name,
                            type=humanize_hog_function_type(function.type),
                            changes=[
                                Change(
                                    type="HogFunction",
                                    action="changed",
                                    field="priority",
                                    before=str(old_order),
                                    after=str(new_order),
                                )
                            ],
                        ),
                    )

                    function.save(update_fields=["execution_order", "updated_at"])

        # Get final ordered list in a single query
        transformations = HogFunction.objects.filter(team=team, type=hog_type, deleted=False).order_by(
            "execution_order"
        )

        serializer = self.get_serializer(transformations, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["POST"])
    def enable_backfills(self, request: Request, *args, **kwargs):
        hog_function = self.get_object()

        # Check if backfill is already enabled
        if hog_function.batch_export_id:
            return Response({"error": "Backfills already enabled for this function"}, status=400)

        # Only event-sourced destinations support backfills
        if hog_function.type != HogFunctionType.DESTINATION:
            return Response(
                {"error": "Backfills are only supported for destination functions."},
                status=400,
            )
        source = (hog_function.filters or {}).get("source", "events")
        if source != "events":
            return Response(
                {"error": "Backfills are only supported for event-sourced destinations."},
                status=400,
            )

        # Check feature flag for backfill-workflows-destination
        team = Team.objects.get(id=self.team_id)
        if not posthoganalytics.feature_enabled(
            "backfill-workflows-destination",
            str(team.uuid),
            groups={"organization": str(team.organization.id)},
            group_properties={
                "organization": {
                    "id": str(team.organization.id),
                    "created_at": team.organization.created_at,
                }
            },
            send_feature_flag_events=False,
        ):
            raise PermissionDenied("Backfilling Workflows is not enabled for this team.")

        try:
            batch_export = batch_exports_api.create_workflows_backfill_export(
                self.team_id,
                hog_function_id=hog_function.id,
                name=hog_function.name or "",
                event_filters=hog_function.filters.get("events", []) if hog_function.filters else [],
                last_modified_by_id=cast(User, request.user).id,
            )
        except InvalidBatchExportFilters as e:
            return Response({"error": str(e)}, status=400)

        hog_function.batch_export_id = batch_export.id
        hog_function.save(update_fields=["batch_export_id"])

        return Response({"batch_export_id": str(batch_export.id)})
