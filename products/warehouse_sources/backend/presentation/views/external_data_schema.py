import uuid
import datetime as dt
import functools
from collections.abc import Callable, Collection, Iterable, Sequence
from typing import Any, Optional, cast

from django.db import transaction
from django.db.models import QuerySet

import structlog
import temporalio
from asgiref.sync import async_to_sync
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_field, extend_schema_view
from rest_framework import filters, serializers, status, viewsets
from rest_framework.exceptions import MethodNotAllowed, PermissionDenied, ValidationError
from rest_framework.permissions import SAFE_METHODS
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.hogql.database.database import Database

from posthog.api.log_entries import LogEntryPagination, LogEntryRequestSerializer, log_entries_response
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import action
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models.user import User
from posthog.permissions import AccessControlPermission, is_service_auth, scopes_caller_lacks
from posthog.utils import str_to_bool

from products.access_control.backend.facade.api import InvalidObjectAccessControlError
from products.access_control.backend.facade.user_access_control import access_level_satisfied_for_resource
from products.access_control.backend.presentation.access_control import UserAccessControlSerializerMixin
from products.data_modeling.backend.facade import api as data_modeling_api
from products.data_modeling.backend.facade.contracts import ViewCadenceSnapshot
from products.data_warehouse.backend.facade.api import (
    cancel_external_data_workflow,
    create_and_register_webhook,
    external_data_workflow_exists,
    get_direct_query_engine,
    get_or_create_webhook_hog_function,
    get_postgres_source_location,
    get_webhook_url,
    is_any_external_data_schema_paused,
    pause_external_data_schedule,
    reconcile_webhook_events,
    sync_cdc_extraction_schedule,
    sync_external_data_job_workflow,
    trigger_external_data_workflow,
    unpause_external_data_schedule,
    update_external_job_status,
)
from products.warehouse_sources.backend.facade.api import route_table_on_enabled_webhook, webhook_issues
from products.warehouse_sources.backend.facade.column_sensitivity import classify_column_sensitivity
from products.warehouse_sources.backend.facade.connector_executor import ConnectorExecutor, get_executor
from products.warehouse_sources.backend.facade.contracts import (
    HISTORY_ACCESS_RULES_NOT_ALLOWED_MESSAGE,
    ConfigValueError,
    HistoryAccessRulesNotAllowedError,
    HistoryTableDropRefusedError,
    LegacyHistoryTableError,
    UndecryptedConfigError,
)
from products.warehouse_sources.backend.facade.incremental_field_model import apply_stored_suggestion
from products.warehouse_sources.backend.facade.models import (
    CDC_SNAPSHOT_LANE_KEY,
    INCREMENTAL_HISTORY_KEY,
    MAX_FULL_REFRESH_INTERVAL_DAYS,
    SCHEDULED_FULL_REFRESH_SYNC_TYPES,
    SCHEMA_RESOURCE_ID_METADATA_KEY,
    DataWarehouseTable,
    ExternalDataJob,
    ExternalDataSchema,
    ExternalDataSchemaDestination,
    ExternalDataSource,
    UnsupportedSyncTypeError,
    clear_masked_column_bounds,
    delete_stale_column_statistics,
    discovered_schema_finder,
    get_hogql_column_name_mapping,
    is_pinned_schema,
    mark_schema_running_unless_halted,
    request_manual_runs,
    resolve_destinations,
    resolve_sync_type,
    revenue_analytics_required_columns,
    self_managed_table_ref,
    sync_frequency_interval_to_sync_frequency,
    sync_frequency_to_sync_frequency_interval,
    update_sync_type_config_keys,
)
from products.warehouse_sources.backend.facade.pipelines import finish_row_tracking
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore, UnreadableSourceInputsError
from products.warehouse_sources.backend.facade.source_management import (
    BUFFER_LANE,
    CDC_RESET_PENDING_KEY,
    CDC_SNAPSHOT_POSITION_KEY,
    HISTORY_NAMING,
    AnySource,
    CDCSourceAdapter,
    Config,
    RowFilterValidationError,
    SourceRegistry,
    SourceSchema,
    WebhookSource,
    add_table_failure_message,
    ambiguous_masked_columns,
    assert_history_table_droppable,
    canonical_source_column_names,
    check_access_rules_copy,
    collision_alias_masked_columns,
    drop_history_table,
    filter_dwh_columns_by_enabled_columns as _filter_dwh_columns_by_enabled_columns,
    fold_column_name,
    get_cdc_adapter,
    hand_reset_to_capture,
    hand_reset_to_capture_if_sync_running,
    history_columns,
    history_destinations_refusal,
    history_naming_unless_taken,
    history_table_name,
    incremental_history_naming_unless_taken,
    incremental_history_refusal,
    is_another_schemas_history_table,
    is_history_table_mode,
    is_incremental_history_enabled_for_team,
    known_source_key,
    masking_key_unavailable,
    metadata_uses_storage_aliases,
    new_history_naming,
    pin_history_naming,
    pinned_history_naming,
    purge_buffer_prefix,
    purge_history_staging,
    read_active_cdc_tables,
    registered_history_columns,
    registered_history_table,
    repair_is_running,
    request_access_rules_copy,
    reserved_column_collisions,
    reserved_column_names,
    resnapshot_stays_in_buffer,
    resolve_column_selection_to_source_names,
    source_type_supports_cdc,
    stage_access_rules_copy,
    stage_handed_over_reset,
    tables_wait_for_repair,
    validate_and_coerce_row_filters,
)
from products.warehouse_sources.backend.facade.types import (
    IncrementalFieldType,
    IncrementalSyncBlockedReason,
    SourceKey,
    WarehouseColumnSensitivity,
    WebhookIssue,
)
from products.warehouse_sources.backend.presentation.history_tracking import (
    report_history_change,
    report_history_table_deleted,
)
from products.warehouse_sources.backend.presentation.sync_frequency_field import SyncFrequencyField
from products.warehouse_sources.backend.presentation.views.destination_links import (
    DestinationLinkSerializer,
    SchemaDestinationsSerializer,
    set_schema_destinations,
)
from products.warehouse_sources.backend.presentation.views.external_data_source import helpers as source_helpers
from products.warehouse_sources.backend.presentation.views.source_api_versions import (
    ExternalDataSourceApiVersionDeprecationSerializer,
    api_version_deprecation_payload,
)

logger = structlog.get_logger(__name__)


def source_supports_column_selection(source_type: str) -> bool:
    """Column selection is available for every registered source: SQL sources project the
    selection into their SELECT, and every other source projects generically before the
    Delta write. Unknown source types stay False so the UI fails closed."""
    try:
        SourceRegistry.get_source(source_type)
    except Exception as e:
        capture_exception(e)
        return False
    return True


def revenue_analytics_protected_columns(schema: ExternalDataSchema) -> list[str]:
    """Raw column names that must stay synced and unmasked while Revenue Analytics is enabled."""
    return list(
        revenue_analytics_required_columns(
            schema.source.source_type,
            schema.name,
            revenue_analytics_enabled=schema.source.is_revenue_analytics_enabled,
        )
    )


def connector_declared_required_columns(source_type: str, schema_name: str) -> tuple[str, ...]:
    """Raw column names declared by the connector itself (primary keys, partition keys) that
    the worker always retains during sync."""
    try:
        source = SourceRegistry.get_source(source_type)
    except Exception:
        return ()
    return source.declared_required_columns(schema_name)


def schema_required_columns(
    schema: ExternalDataSchema,
    *,
    primary_key_columns: Sequence[str] | None = None,
    incremental_field: str | None = None,
    use_overrides: bool = False,
    include_revenue_analytics: bool = True,
) -> list[str]:
    """Column names the worker always retains during sync: saved keys, incremental cursor,
    partition keys, connector-declared keys, and Revenue Analytics dependencies."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(column: str | None) -> None:
        if column and column not in seen:
            seen.add(column)
            ordered.append(column)

    effective_pks = primary_key_columns if use_overrides else schema.primary_key_columns
    effective_inc = incremental_field if use_overrides else schema.incremental_field
    for pk in effective_pks or ():
        _add(pk)
    _add(effective_inc)
    for partition_key in schema.partitioning_keys_override or ():
        _add(partition_key)
    for partition_key in schema.partitioning_keys or ():
        _add(partition_key)
    for declared in connector_declared_required_columns(schema.source.source_type, schema.name):
        _add(declared)
    if include_revenue_analytics:
        for protected in revenue_analytics_protected_columns(schema):
            _add(protected)
    return ordered


def required_columns_excluded_error(
    enabled_columns: Sequence[str],
    required_columns: Sequence[str],
    known_columns: Collection[str],
) -> str | None:
    if not required_columns:
        return None
    known_folded = {fold_column_name(column) for column in known_columns}
    applicable = [col for col in required_columns if not known_folded or fold_column_name(col) in known_folded]
    enabled_folded = {fold_column_name(column) for column in enabled_columns}
    missing = [col for col in applicable if fold_column_name(col) not in enabled_folded]
    if missing:
        cols = ", ".join(missing)
        return f"Columns required for syncing cannot be excluded: {cols}."
    return None


def revenue_analytics_excluded_columns_error(
    enabled_columns: Sequence[str],
    required_columns: Sequence[str],
    known_columns: Collection[str],
) -> str | None:
    if not required_columns:
        return None
    known_folded = {fold_column_name(column) for column in known_columns}
    applicable = [col for col in required_columns if not known_folded or fold_column_name(col) in known_folded]
    enabled_folded = {fold_column_name(column) for column in enabled_columns}
    missing = [col for col in applicable if fold_column_name(col) not in enabled_folded]
    if missing:
        return (
            "These columns are required by Revenue analytics and can't be deselected while Revenue analytics is "
            f"enabled: {sorted(missing)}. Turn off Revenue analytics on this source to exclude them."
        )
    return None


def revenue_analytics_masked_columns_error(
    masked_columns: Sequence[str],
    required_columns: Sequence[str],
) -> str | None:
    if not required_columns:
        return None
    required_folded = {fold_column_name(column) for column in required_columns}
    conflicting = [col for col in masked_columns if fold_column_name(col) in required_folded]
    if conflicting:
        return (
            "These columns are required by Revenue analytics and can't be masked while Revenue analytics is "
            f"enabled: {sorted(conflicting)}. Turn off Revenue analytics on this source to mask them."
        )
    return None


def source_supports_row_filters(source_type: str) -> bool:
    try:
        source = SourceRegistry.get_source(source_type)
    except Exception as e:
        capture_exception(e)
        return False
    # `bool()` guards against test mocks whose attribute access returns a Mock — orjson can't serialize.
    return bool(source.supports_row_filters)


ON_DEMAND_SYNC_ERROR = "This table syncs only when its data changes, so its sync schedule can't be turned on."


def source_syncs_on_demand(source_type: str) -> bool:
    try:
        source = SourceRegistry.get_source(source_type)
    except Exception as e:
        capture_exception(e)
        return False
    return source.syncs_on_demand is True


PINNED_TABLE_IDS_CONTEXT_KEY = "pinned_table_ids"
WEBHOOK_ISSUES_CONTEXT_KEY = "webhook_issues"
WEBHOOK_EVENT_RECONCILES_CONTEXT_KEY = "webhook_event_reconciles"
VIEW_CADENCE_SNAPSHOTS_CONTEXT_KEY = "view_cadence_snapshots"


def pinned_table_ids(schemas: Iterable[ExternalDataSchema], team_id: int) -> dict[uuid.UUID, uuid.UUID]:
    """The live table each unlinked schema pins in its metadata, such as a migrated table before its first sync.

    One team-scoped query for all schemas. A pin that names another team's table or a deleted one is left out.
    """
    pins: dict[uuid.UUID, uuid.UUID] = {}
    for schema in schemas:
        ref = self_managed_table_ref(schema) if schema.table_id is None else None
        if ref is None:
            continue
        try:
            pins[schema.pk] = uuid.UUID(ref.table_id)
        except ValueError:
            continue
    if not pins:
        return {}
    live = set(
        DataWarehouseTable.objects.filter(team_id=team_id, pk__in=set(pins.values()), deleted=False).values_list(
            "pk", flat=True
        )
    )
    return {schema_id: table_id for schema_id, table_id in pins.items() if table_id in live}


def _enabled_webhook_table_names(schema: ExternalDataSchema) -> list[str]:
    """Every enabled webhook-sync table of the schema's source.

    A provider's event sync takes the full set it should subscribe to; some replace the subscription
    with it, so passing only the table just enabled would drop the events of the others.
    """
    return list(
        ExternalDataSchema.objects.filter(
            team_id=schema.team_id,
            source_id=schema.source_id,
            deleted=False,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
        )
        .order_by("name")
        .values_list("name", flat=True)
    )


def webhook_not_registered(schema: ExternalDataSchema, context: dict[str, Any]) -> bool:
    """Whether the schema syncs by webhook but its source has no enabled webhook. Kept for API compatibility."""
    return webhook_issue(schema, context) == WebhookIssue.NOT_REGISTERED


def webhook_issue(schema: ExternalDataSchema, context: dict[str, Any]) -> WebhookIssue | None:
    """A list fills `WEBHOOK_ISSUES_CONTEXT_KEY` up front with `webhook_issues`; otherwise each schema looks itself up."""
    issues: dict[uuid.UUID, WebhookIssue | None] = context.setdefault(WEBHOOK_ISSUES_CONTEXT_KEY, {})
    if schema.id not in issues:
        issues.update(webhook_issues(schema.team_id, [schema]))
    return issues[schema.id]


def linked_table_id(schema: ExternalDataSchema, context: dict[str, Any]) -> uuid.UUID | None:
    """The schema's table id: its linked table, else the live table its metadata pins."""
    if schema.table_id is not None:
        return None if schema.table is None or schema.table.deleted else schema.table_id
    pinned = context.get(PINNED_TABLE_IDS_CONTEXT_KEY)
    if pinned is None:
        pinned = pinned_table_ids([schema], schema.team_id)
    return pinned.get(schema.pk)


def manual_sync_refusal(source_model: ExternalDataSource) -> str | None:
    try:
        source = SourceRegistry.get_source(source_model.source_type)
    except Exception as e:
        capture_exception(e)
        return None
    return source.manual_sync_refusal(source_model)


def _discovery_error_response(source_impl: AnySource, error: Exception) -> Response:
    """A 400 with the error's message. Only an error the source doesn't classify goes to error tracking.

    A failure that the source itself classifies is an expected customer or upstream condition rather
    than a bug, and must not flood error tracking. Both maps count: a non-retryable match names
    something only the customer can fix, such as bad credentials, and a retryable match names a
    transient failure `get_retryable_errors` already exists to keep out of error tracking.
    Mirrors `refresh_schemas`'s `_classify_refresh_schemas_error`.
    """
    error_text = str(error)
    expected_patterns = (*source_impl.get_non_retryable_errors(), *source_impl.get_retryable_errors())
    if not any(pattern and pattern in error_text for pattern in expected_patterns):
        capture_exception(error)
    return Response(status=status.HTTP_400_BAD_REQUEST, data={"message": error_text})


def describe_pinned(
    executor: ConnectorExecutor, source_type: SourceKey, config: Config, schema: ExternalDataSchema
) -> SourceSchema | None:
    """The source's own description of a pinned schema, or None when the schema isn't pinned or the
    source can't describe it. The source also checks that the credentials can read the schema's data."""
    if not is_pinned_schema(schema):
        return None
    return executor.describe_schema(source_type, config, schema.team_id, schema.name, schema.schema_metadata or {})


def discover_existing_schema(
    executor: ConnectorExecutor,
    source_type: SourceKey,
    config: Config,
    schema: ExternalDataSchema,
    api_version: str | None,
) -> list[SourceSchema]:
    """What the source reports for one stored schema. Discovery can't report a pinned schema, so the
    source describes a pinned schema from its stored definition when it can."""
    pinned = describe_pinned(executor, source_type, config, schema)
    if pinned is not None:
        return [pinned]
    return executor.discover_schemas(source_type, config, schema.team_id, names=[schema.name], api_version=api_version)


def xmin_unavailable_errors(
    source: ExternalDataSource, schemas: Sequence[ExternalDataSchema], api_version: str | None
) -> dict[str, str | None]:
    """Why each schema can't move to xmin replication, or None when it can, keyed by schema id.

    One discovery call covers every unpinned table, so a bulk switch connects to the source once,
    not once per table. A failed discovery gets its own message, so a connection problem is not
    reported as a table without xmin.
    """

    def unavailable(schema: ExternalDataSchema) -> str:
        return (
            f"xmin replication is not available for table '{schema.name}'. "
            "It requires a Postgres heap table or materialized view on PostgreSQL 13+."
        )

    def check_failed(schema: ExternalDataSchema, reason: str) -> str:
        return f"Couldn't check whether {schema.name} supports xmin replication. {reason}"

    try:
        source_inputs = SourceInputsStore.load(source)
    except UnreadableSourceInputsError:
        return {str(schema.id): check_failed(schema, UNREADABLE_SOURCE_CONFIG_ERROR) for schema in schemas}
    if not source_inputs:
        return {str(schema.id): unavailable(schema) for schema in schemas}
    try:
        source_type = known_source_key(source.source_type)
        source_impl = SourceRegistry.get_source(source_type)
        config = source_impl.parse_config(source_inputs)
    except Exception:
        return {str(schema.id): unavailable(schema) for schema in schemas}

    executor = get_executor(source.team_id)
    discovered: list[SourceSchema] = []
    try:
        unpinned_names: list[str] = []
        for schema in schemas:
            pinned = describe_pinned(executor, source_type, config, schema)
            if pinned is None:
                unpinned_names.append(schema.name)
            else:
                discovered.append(pinned)
        if unpinned_names:
            discovered.extend(
                executor.discover_schemas(
                    source_type, config, source.team_id, names=unpinned_names, api_version=api_version
                )
            )
    except Exception as e:
        message, is_expected_source_error = source_helpers._classify_refresh_schemas_error(source_impl, e)
        if not is_expected_source_error:
            capture_exception(e, {"source_type": source.source_type, "source_id": str(source.id)})
        return {str(schema.id): check_failed(schema, f"{message} Try again.") for schema in schemas}

    xmin_table_names = {discovered_schema.name for discovered_schema in discovered if discovered_schema.supports_xmin}
    return {str(schema.id): None if schema.name in xmin_table_names else unavailable(schema) for schema in schemas}


def source_row_filter_columns(source_type: str, schema_name: str) -> tuple[Any, ...] | None:
    """The columns a row filter on this schema may use, or None when any column of the table may.

    Each column has `name`, `data_type` and `operators`. The class stays inside the sources
    package, so this layer does not name it.
    """
    try:
        source = SourceRegistry.get_source(source_type)
    except Exception as e:
        capture_exception(e)
        return None
    return source.row_filter_columns_for_schema(schema_name)


@functools.cache
def _resync_history_limits(source_type: str) -> dict[str, int]:
    # The credential-free catalog is defined in code, so one read per source type holds for the process.
    try:
        source = SourceRegistry.get_source(source_type)
    except Exception as e:
        capture_exception(e)
        return {}
    return {
        table["name"]: table["resync_history_limit_days"]
        for table in source.get_documented_tables()
        if table.get("resync_history_limit_days") is not None
    }


def source_resync_history_limit_days(source_type: str, schema_name: str) -> int | None:
    """How many days of history a resync of this schema re-imports, or None when it restores everything."""
    return _resync_history_limits(source_type).get(schema_name)


def source_requires_exact_column_metadata(source_type: str) -> bool:
    """Whether enabled column names are interpolated into a source-side query.

    These sources require exact source identifiers. Warehouse table columns have already
    passed through dlt normalization, so they are not a safe fallback for configuration.

    This is intentionally narrower than ``source_supports_column_selection``: the latter
    also includes sources whose columns are projected generically after extraction.
    """
    try:
        source = SourceRegistry.get_source(source_type)
    except Exception as e:
        capture_exception(e)
        # Unknown source types already fail the broader column-selection check. Keep the
        # read path available so a registry failure does not also blank column descriptions.
        return False
    return bool(source.supports_column_selection)


_CDC_WRITE_TARGETS_BY_TABLE_MODE: dict[str, frozenset[str]] = {
    "consolidated": frozenset({"consolidated"}),
    "cdc_only": frozenset({"cdc_history"}),
    "both": frozenset({"consolidated", "cdc_history"}),
}


def _cdc_table_mode_change_needs_resnapshot(old_mode: str | None, new_mode: str | None) -> bool:
    """True when the new mode adds a physical write target (consolidated and/or cdc history table)."""
    if old_mode == new_mode:
        return False
    old_targets = _CDC_WRITE_TARGETS_BY_TABLE_MODE.get(old_mode or "", frozenset())
    new_targets = _CDC_WRITE_TARGETS_BY_TABLE_MODE.get(new_mode or "", frozenset())
    return bool(new_targets - old_targets)


def _refuse_ineligible_incremental_history(payload: dict[str, Any]) -> None:
    refusal = incremental_history_refusal(
        incremental_field=payload.get("incremental_field"),
        incremental_field_type=payload.get("incremental_field_type"),
    )
    if refusal:
        raise ValidationError(refusal)


def _refuse_a_legacy_history_table(instance: ExternalDataSchema) -> None:
    try:
        incremental_history_naming_unless_taken(instance)
    except LegacyHistoryTableError as e:
        raise ValidationError(str(e)) from e


def _apply_incremental_history_mode(
    instance: ExternalDataSchema, data: dict[str, Any], payload: dict[str, Any], history_mode_before: str | None
) -> bool:
    """Store an incremental schema's output tables, and return whether its table must load again.

    `payload` is the schema's own config, so the mode it had comes from `history_mode_before`.
    """
    mode = data.get("cdc_table_mode")
    # A CDC schema's history is no choice of incremental history, so a switch from CDC chooses it again.
    chosen_before = history_mode_before if instance.is_incremental else None
    # The form sends the mode it shows on every save, so an unchanged mode needs neither the flag nor a check.
    if mode not in _CDC_WRITE_TARGETS_BY_TABLE_MODE or mode == (chosen_before or "consolidated"):
        return False
    if mode == "consolidated":
        payload.pop(INCREMENTAL_HISTORY_KEY, None)
    else:
        if not is_incremental_history_enabled_for_team(instance.team):
            raise ValidationError("History tables for incremental syncs are not enabled for this organization.")
        if not SourceRegistry.get_source(known_source_key(instance.source.source_type)).supports_incremental_history:
            raise ValidationError(
                "This source can't keep a history table, because it replaces rows by file instead of merging them by key."
            )
        _refuse_a_legacy_history_table(instance)
        _refuse_ineligible_incremental_history(payload)
        if refusal := history_destinations_refusal(instance.team_id, instance.id, history_only=mode == "cdc_only"):
            raise ValidationError(refusal)
        payload[INCREMENTAL_HISTORY_KEY] = True
    payload["cdc_table_mode"] = mode
    if instance.table is None or not _cdc_table_mode_change_needs_resnapshot(
        history_mode_before or "consolidated", mode
    ):
        return False
    if is_any_external_data_schema_paused(instance.team_id):
        raise ValidationError(
            "Monthly sync limit reached. Please increase your billing limit before changing "
            "the output tables, because the table has to sync again in full."
        )
    return True


def _concrete_field_names(validated_data: dict[str, Any]) -> list[str]:
    """The schema columns this payload writes, for a save() that leaves every other column alone.

    updated_at is auto_now, and Django only refreshes an auto_now field named in update_fields.
    """
    columns = {field.name for field in ExternalDataSchema._meta.concrete_fields}
    return [*(key for key in validated_data if key in columns), "updated_at"]


def _reset_cdc_for_full_resnapshot(instance: ExternalDataSchema) -> None:
    """Cancel any running workflow and reset schema state so the next run does a full snapshot.

    While the cancelled sync could still hand over, the reset is left to capture instead.

    Must save before triggering: the workflow reloads the schema, and a stale
    `cdc_mode='streaming'` sends it to the change buffer instead of the snapshot.
    """
    if hand_reset_to_capture_if_sync_running(instance, logger):
        return

    # Merge under a row lock so the reset can't clobber a concurrent CDC extract activity's
    # sync_type_config writes (and the status/initial_sync_complete save below skips the JSON
    # column, leaving no second window for the merged config to be overwritten).
    updates: dict[str, Any] = {"reset_pipeline": True, "cdc_mode": "snapshot"}
    removes = ["cdc_last_log_position", CDC_RESET_PENDING_KEY]
    if resnapshot_stays_in_buffer(instance):
        updates[CDC_SNAPSHOT_LANE_KEY] = BUFFER_LANE
    instance.sync_type_config = update_sync_type_config_keys(
        instance.id, instance.team_id, updates=updates, removes=removes
    )
    instance.initial_sync_complete = False
    instance.save(update_fields=["initial_sync_complete", "updated_at"])

    try:
        trigger_external_data_workflow(instance)
    except temporalio.service.RPCError as e:
        # Leave the status untouched so the Syncs UI doesn't show RUNNING for a workflow that never
        # started. The sync_type_config mutations stay; the schema's intent is still "do a
        # re-snapshot next run".
        logger.exception(
            "Could not trigger external data workflow after re-snapshot reset",
            schema_id=str(instance.id),
            exc_info=e,
        )
        return

    mark_schema_running_unless_halted(instance)


# A schedule divides the sync time of day by the cadence, so a null interval cannot build one.
NO_SYNC_FREQUENCY_ERROR = (
    "This table has no sync frequency, so its sync cannot be scheduled. Set a sync frequency first."
)

# The stored source settings cannot be read, for example after the instance encryption keys change.
# Only new settings from the user can fix this, so it is not a bug to report.
UNREADABLE_SOURCE_CONFIG_ERROR = (
    "PostHog could not read the saved settings for this source. Reconnect the source, then try again."
)

# A CDC table's own schedule loads its captured changes, and the change buffer expires them after 14
# days, so a slower schedule would lose changes for good.
CDC_MAX_SYNC_FREQUENCY_INTERVAL = dt.timedelta(days=7)
CDC_SYNC_FREQUENCY_TOO_SLOW_ERROR = (
    "Change data capture keeps captured changes for 14 days, so this table must sync at least weekly. "
    "Choose Weekly or a shorter interval."
)

SCHEDULED_FULL_REFRESH_SYNC_TYPE_ERROR = (
    "Scheduled full refreshes are only available for incremental, append only, and xmin syncs. "
    "Change the sync method first."
)

SCHEDULED_FULL_REFRESH_TOO_SHORT_ERROR = (
    "A full refresh runs on a scheduled sync, so the interval must be at least {days} days. "
    "Choose a longer interval, or sync more often."
)

FULL_REFRESH_TIME_OF_DAY_HELP_TEXT = (
    "UTC time of day (HH:MM:SS) that scheduled full refreshes are due, for example outside working hours. "
    "The refresh runs on the first scheduled sync from up to an hour before this time, so on a table that "
    "syncs every few hours it can run hours later. Each interval counts from the slot of this time that the last "
    "refresh or save served, where a slot less than an hour away counts as served. Saving a new time restarts "
    "the clock, so the first refresh after a save can come up to a day before a full interval has passed. "
    "Null counts the interval from when it was saved or from the last full resync. Cleared when "
    "full_refresh_interval_days is null."
)


def _trigger_schema_sync(instance: ExternalDataSchema) -> None:
    """Trigger the schema's sync, creating its Temporal schedule first if it has none.

    A schema can reach the UI with no schedule behind it (never created, or dropped), and
    triggering one that isn't there raises NOT_FOUND. Retrying can't fix that, so recover the
    same way the source-level reload does instead of dead-ending a single table's sync. Recovery
    needs a cadence to build the schedule from, so a schema without one is reported to the caller.
    """
    try:
        trigger_external_data_workflow(instance)
    except temporalio.service.RPCError as e:
        if e.status != temporalio.service.RPCStatusCode.NOT_FOUND:
            raise
        if instance.sync_frequency_interval is None:
            raise ValidationError(NO_SYNC_FREQUENCY_ERROR)
        sync_external_data_job_workflow(instance, create=True, should_sync=instance.should_sync)


def _sync_now_for_shorter_cadence(instance: ExternalDataSchema) -> None:
    """Start a sync after the user shortened the cadence, with the same guards as a manual sync.

    The new cadence is already saved and scheduled, so a failed start, including a failed Temporal
    connection, is logged and does not fail the request. The next scheduled run then syncs the table.

    The status is not set to Running here. A run in failure backoff exits before it creates a job,
    so only the job-creation activity knows that a sync started.
    """
    if manual_sync_refusal(instance.source) is not None or is_any_external_data_schema_paused(instance.team_id):
        return
    try:
        trigger_external_data_workflow(instance)
    except Exception as e:
        logger.exception(
            "Could not start a sync after the sync frequency got shorter",
            schema_id=str(instance.id),
            exc_info=e,
        )


def resync_schema(instance: ExternalDataSchema) -> Response:
    refusal = manual_sync_refusal(instance.source)
    if refusal is not None:
        return Response(status=status.HTTP_400_BAD_REQUEST, data={"message": refusal})

    if is_any_external_data_schema_paused(instance.team_id):
        return Response(
            status=status.HTTP_400_BAD_REQUEST,
            data={"message": "Monthly sync limit reached. Please increase your billing limit to resume syncing."},
        )

    cdc_resync = instance.is_cdc
    if cdc_resync:
        # Capture must finish a reset that overlaps a running streaming sync.
        if hand_reset_to_capture_if_sync_running(instance, logger):
            return Response(status=status.HTTP_200_OK)
    else:
        latest_running_job = (
            ExternalDataJob.objects.filter(schema_id=instance.pk, team_id=instance.team_id)
            .order_by("-created_at")
            .first()
        )
        if latest_running_job and latest_running_job.workflow_id and latest_running_job.status == "Running":
            cancel_external_data_workflow(latest_running_job.workflow_id)

    updates: dict[str, Any] = {"reset_pipeline": True}
    removes: list[str] = []
    if cdc_resync:
        updates["cdc_mode"] = "snapshot"
        removes = ["cdc_last_log_position", CDC_RESET_PENDING_KEY]
        # Keep buffered changes that capture wrote after the snapshot began.
        if resnapshot_stays_in_buffer(instance):
            updates[CDC_SNAPSHOT_LANE_KEY] = BUFFER_LANE

    # Save the reset before the workflow reads this schema, under the helper's row lock.
    extra: dict[str, Any] = {"initial_sync_complete": False} if cdc_resync else {}
    instance.sync_type_config = update_sync_type_config_keys(
        instance.id, instance.team_id, updates=updates, removes=removes, extra_model_fields=extra
    )
    if cdc_resync:
        instance.initial_sync_complete = False

    try:
        _trigger_schema_sync(instance)
    except temporalio.service.RPCError as e:
        # Leave the reset pending, but do not show Running without a workflow.
        logger.exception(f"Could not trigger external data job for schema {instance.id}", exc_info=e)
        return Response(
            data={"detail": "Couldn't start the sync. Try again in a few minutes."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    mark_schema_running_unless_halted(instance)
    return Response(status=status.HTTP_200_OK)


# Sync frequencies below the 5-minute floor. No longer accepted as input (dropped from the
# serializer's choices), but rows written before the floor may still carry one until the
# migrate_sub_5min_sync_frequencies command bumps them — so the interval mappings keep parsing
# "1min" and the update path clamps instead of erroring.
LEGACY_SUB_FLOOR_SYNC_FREQUENCIES = {"1min"}
FLOOR_SYNC_FREQUENCY = "5min"


@extend_schema_field(
    {
        "type": "array",
        "nullable": True,
        "items": {
            "type": "object",
            "properties": {
                "column": {"type": "string"},
                # Not an OpenAPI `enum`: the operators are punctuation with no nameable identifier,
                # so orval collapses the enum to duplicate empty-string keys (`'': '>'`, …) in the
                # generated clients. Keep it a plain string and list the allowed values in the
                # description; validation is enforced server-side regardless.
                "operator": {
                    "type": "string",
                    "description": 'One of: > >= < <= = != IN "NOT IN".',
                },
                "value": {
                    "description": (
                        "Comparison value; must match the column's type. For `IN` / `NOT IN`, a "
                        "comma-separated list (e.g. `1, 2, 3` or `'a','b'`)."
                    )
                },
            },
            "required": ["column", "operator", "value"],
        },
    }
)
class RowFiltersField(serializers.JSONField):
    """Typed JSON field for the list of `{column, operator, value}` row-filter predicates."""


def unsupported_row_filter_reason(*, is_direct_query: bool, is_cdc: bool) -> str | None:
    """Row filters are only enforced on snapshot-style syncs, which apply them as a `WHERE`
    clause. Direct-query sources read tables live and CDC streams WAL changes — both bypass that
    query, so a saved filter would silently leave excluded rows visible. Reject those up front.

    This covers every direct engine (Postgres, MySQL, Snowflake): none of the live-query executors
    apply the predicates, so accepting a filter would be a silent data-restriction bypass.
    """
    if is_direct_query:
        return (
            "Row filters are not supported for direct-query sources — "
            "tables are queried live and filters cannot be enforced at the source."
        )
    if is_cdc:
        return (
            "Row filters are not supported for CDC schemas — change-stream rows are "
            "replicated without these predicates, so filtered rows would still sync."
        )
    return None


def live_query_unavailable_reason(
    *,
    source_serves_live_queries: bool,
    engine_supports_live_tables: bool,
    has_row_filters: bool,
    has_masked_columns: bool,
    has_column_metadata: bool,
) -> str | None:
    """Why a table can't be made queryable live without syncing it, or None when it can.

    A live query reads the upstream table directly, so it can't apply the row filters or masks a
    sync would. The live table is built from the stored column metadata, so it needs some.
    """
    if not source_serves_live_queries:
        return "Live queries are only available on synced sources that have live queries turned on."
    if not engine_supports_live_tables:
        return "Unsynced tables can't be queried live on this type of source yet."
    if has_row_filters:
        return "Tables with row filters can't be queried live, because a live query reads every row."
    if has_masked_columns:
        return "Tables with masked columns can't be queried live, because a live query reads the original values."
    if not has_column_metadata:
        return 'This table has no column information yet. Run "Pull new schemas" on the source, then try again.'
    return None


def schema_live_query_unavailable_reason(
    schema: ExternalDataSchema, *, row_filters: object, masked_columns: object
) -> str | None:
    # Function-local: these modules pull the direct-SQL drivers and engine helpers.
    from posthog.hogql.direct_sql.capability import is_direct_capable  # noqa: PLC0415

    from products.data_warehouse.backend.facade.direct_query import LIVE_TABLE_ENGINES  # noqa: PLC0415

    source = schema.source
    metadata = schema.schema_metadata
    return live_query_unavailable_reason(
        source_serves_live_queries=(
            source.access_method == ExternalDataSource.AccessMethod.WAREHOUSE and is_direct_capable(source)
        ),
        engine_supports_live_tables=source.direct_engine in LIVE_TABLE_ENGINES,
        has_row_filters=bool(row_filters),
        has_masked_columns=bool(masked_columns),
        has_column_metadata=isinstance(metadata, dict) and bool(metadata.get("columns")),
    )


def _apply_primary_key_columns(
    data: dict[str, Any],
    payload: dict[str, Any],
    instance: Any,
    label: str,
) -> None:
    """Apply primary_key_columns from request data to the sync_type_config payload.

    Raises ValidationError if an established PK changed after data has been synced, or if a switch to
    this sync type leaves no PK set.
    """
    new_pk = data.get("primary_key_columns")
    if new_pk:
        old_pk = payload.get("primary_key_columns")
        # A table synced without a key (full refresh, say) has no merge identity to break, so
        # its first key is allowed. Only swapping an established key is refused.
        if old_pk and new_pk != old_pk and instance.table is not None:
            raise ValidationError(
                "Primary key cannot be changed after data has been synced. "
                "Delete the synced data first, then change the primary key."
            )
        payload["primary_key_columns"] = new_pk
    # A table already on this sync type keeps taking edits without a key: the sync resolves one
    # from the source, or fails with its own error when the table has none.
    elif not payload.get("primary_key_columns") and data.get("sync_type") != instance.sync_type:
        raise ValidationError(
            f"{label} requires a primary key on table '{instance.name}'. "
            "Select its primary key columns when you choose the sync method, "
            "or add a primary key on the source table."
        )


@frozen
class _SchemaSnapshotMapping:
    column_source_names: dict[str, str] | None
    ambiguous_storage_columns: set[str]


def _schema_snapshot_mapping(schema: ExternalDataSchema) -> _SchemaSnapshotMapping:
    """Resolve the active snapshot's server-owned storage-to-source mapping for a schema."""
    config = schema.sync_type_config if isinstance(schema.sync_type_config, dict) else {}
    table = schema.table
    if table is not None:
        table_key = str(table.id)
        if table.queryable_folder:
            raw_by_folder = config.get("snapshot_column_mappings_by_folder")
            folder_entry = (
                raw_by_folder.get(f"{table_key}:{table.queryable_folder}") if isinstance(raw_by_folder, dict) else None
            )
            if isinstance(folder_entry, dict) and isinstance(folder_entry.get("mapping"), dict):
                raw_ambig = folder_entry.get("ambiguous")
                return _SchemaSnapshotMapping(
                    column_source_names={
                        k: v for k, v in folder_entry["mapping"].items() if isinstance(k, str) and isinstance(v, str)
                    },
                    ambiguous_storage_columns={c for c in raw_ambig if isinstance(c, str)}
                    if isinstance(raw_ambig, list)
                    else set(),
                )
        raw_folders = config.get("column_source_names_folder_by_table_id")
        recorded_folder = raw_folders.get(table_key) if isinstance(raw_folders, dict) else None
        if isinstance(recorded_folder, str) and recorded_folder and table.queryable_folder != recorded_folder:
            raw_ambig_by_table = config.get("ambiguous_storage_columns_by_table_id")
            raw_table_ambig = raw_ambig_by_table.get(table_key) if isinstance(raw_ambig_by_table, dict) else None
            return _SchemaSnapshotMapping(
                column_source_names=None,
                ambiguous_storage_columns={c for c in raw_table_ambig if isinstance(c, str)}
                if isinstance(raw_table_ambig, list)
                else set(),
            )
        raw_by_table = config.get("column_source_names_by_table_id")
        raw_table_map = raw_by_table.get(table_key) if isinstance(raw_by_table, dict) else None
        if isinstance(raw_table_map, dict):
            raw_ambig_by_table = config.get("ambiguous_storage_columns_by_table_id")
            raw_table_ambig = raw_ambig_by_table.get(table_key) if isinstance(raw_ambig_by_table, dict) else None
            return _SchemaSnapshotMapping(
                column_source_names={
                    k: v for k, v in raw_table_map.items() if isinstance(k, str) and isinstance(v, str)
                },
                ambiguous_storage_columns={c for c in raw_table_ambig if isinstance(c, str)}
                if isinstance(raw_table_ambig, list)
                else set(),
            )
    raw_map = config.get("column_source_names")
    raw_ambig = config.get("ambiguous_storage_columns")
    return _SchemaSnapshotMapping(
        column_source_names={k: v for k, v in raw_map.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(raw_map, dict)
        else None,
        ambiguous_storage_columns={c for c in raw_ambig if isinstance(c, str)}
        if isinstance(raw_ambig, list)
        else set(),
    )


def _resolved_saved_enabled_columns(schema: ExternalDataSchema) -> list[str] | None:
    """Resolve any legacy alias-based `schema.enabled_columns` into exact source identifiers."""
    if schema.enabled_columns is None:
        return None
    enabled = [c for c in schema.enabled_columns if isinstance(c, str)]
    config = schema.sync_type_config if isinstance(schema.sync_type_config, dict) else {}
    if config.get("enabled_columns_are_source_names") is True:
        return enabled
    snapshot = _schema_snapshot_mapping(schema)
    metadata = schema.schema_metadata if isinstance(schema.schema_metadata, dict) else None
    raw_legacy_map = config.get("legacy_enabled_columns_mapping")
    raw_legacy_ambig = config.get("legacy_enabled_columns_ambiguous")
    if isinstance(raw_legacy_map, dict):
        selection_mapping: dict[str, str] | None = {
            k: v for k, v in raw_legacy_map.items() if isinstance(k, str) and isinstance(v, str)
        }
        selection_ambiguous: set[str] = (
            {c for c in raw_legacy_ambig if isinstance(c, str)} if isinstance(raw_legacy_ambig, list) else set()
        )
        uses_aliases = True
    else:
        selection_mapping = snapshot.column_source_names
        selection_ambiguous = snapshot.ambiguous_storage_columns
        uses_aliases = metadata_uses_storage_aliases(metadata, selection_mapping)
    known = canonical_source_column_names(metadata, snapshot.column_source_names, snapshot.ambiguous_storage_columns)
    resolved = resolve_column_selection_to_source_names(
        enabled,
        column_source_names=selection_mapping,
        known_source_columns=known,
        ambiguous_storage_columns=selection_ambiguous,
        selection_uses_storage_aliases=uses_aliases,
    )
    return resolved.columns


def _source_column_names(instance: ExternalDataSchema) -> set[str]:
    """The columns discovery recorded, which are the source's own."""
    snapshot = _schema_snapshot_mapping(instance)
    return set(
        canonical_source_column_names(
            instance.schema_metadata if isinstance(instance.schema_metadata, dict) else None,
            snapshot.column_source_names,
            snapshot.ambiguous_storage_columns,
        )
    )


SENSITIVITY_SCHEMA = {
    "type": "string",
    "nullable": True,
    "enum": [*WarehouseColumnSensitivity.values, None],
    "description": "The kind of personal or secret data the column's name and type suggest, or null.",
}


MASKING_KEY_UNAVAILABLE_ERROR = (
    "Column masking isn't set up on this PostHog instance. "
    "Set WAREHOUSE_COLUMN_MASKING_KEY to a secret of at least 32 characters, then try again."
)


def masked_key_conflict_error(
    masked_columns: list[str],
    primary_key_columns: Iterable[str] | None,
    incremental_fields: Iterable[str | None],
    partition_keys: Iterable[str] = (),
) -> str | None:
    # A partition column is read as a date or a number to pick the partition, which a digest is not.
    protected = {
        fold_column_name(column)
        for column in [*(primary_key_columns or []), *partition_keys, *incremental_fields]
        if column
    }
    conflicting = [column for column in masked_columns if fold_column_name(column) in protected]
    if conflicting:
        return f"Primary-key, incremental-field and partition columns can't be masked: {sorted(conflicting)}."
    return None


WEBHOOK_ONLY_MASKING_ERROR = (
    "Column masking isn't supported for webhook-only tables because previously synced rows can't be re-synced "
    "from the source."
)
WEBHOOK_ONLY_MASKING_UNCONFIRMED_ERROR = (
    "Couldn't verify whether this table can be re-synced from the source. Check the source connection and try again."
)


def masked_columns_error(
    masked_columns: list[str],
    *,
    source_type: str,
    is_direct_query: bool,
    source_columns: Iterable[object],
    primary_key_columns: Iterable[str] | None,
    incremental_fields: Iterable[str | None],
    partition_keys: Iterable[str] = (),
    is_webhook_only: bool = False,
) -> str | None:
    """Why this mask cannot be saved, or None. `source_columns` is empty when no columns are known yet."""
    # A direct query source never syncs, so a saved mask would protect nothing.
    if is_direct_query:
        return "Column masking is not supported for direct query sources."
    if is_webhook_only:
        return WEBHOOK_ONLY_MASKING_ERROR
    if not source_supports_column_selection(source_type):
        return "Column masking is not supported for this source type."
    if masking_key_unavailable():
        return MASKING_KEY_UNAVAILABLE_ERROR
    known = [name for name in source_columns if isinstance(name, str)]
    # A mask that names no real column hashes nothing, so the intended column would sync in plaintext.
    if not known:
        return "Can't mask columns before the table's columns are known. Sync the table once, then try again."
    known_folded = {fold_column_name(name) for name in known}
    unknown = [column for column in masked_columns if fold_column_name(column) not in known_folded]
    if unknown:
        return (
            f"Unknown columns in masked_columns: {sorted(unknown)}. "
            "Run `Pull new schemas` to refresh available columns."
        )
    ambiguous = ambiguous_masked_columns(masked_columns, known)
    if ambiguous:
        return (
            f"Can't mask columns whose names collide after normalization: {sorted(ambiguous)}. "
            "Rename the source columns so they differ by more than case."
        )
    return masked_key_conflict_error(masked_columns, primary_key_columns, incremental_fields, partition_keys)


def canonical_masked_columns(masked_columns: list[str], source_columns: Iterable[str]) -> list[str]:
    """Each mask under its column's own name, once. The UI compares names exactly."""
    by_folded: dict[str, str] = {}
    for name in source_columns:
        by_folded.setdefault(fold_column_name(name), name)
    return list(dict.fromkeys(by_folded.get(fold_column_name(column), column) for column in masked_columns))


def _bump_column_selection_generation(config: dict[str, Any]) -> None:
    current = config.get("column_selection_generation")
    config["column_selection_generation"] = (
        current if isinstance(current, int) and not isinstance(current, bool) else 0
    ) + 1


def _bump_mask_rebuild_generation(
    config: dict[str, Any],
    *,
    previous_masked_columns: Iterable[str] | None = None,
    new_masked_columns: Iterable[str] | None = None,
    retained_table_ids: Iterable[uuid.UUID] = (),
) -> None:
    current = config.get("mask_rebuild_generation")
    config["mask_rebuild_generation"] = (current if isinstance(current, int) else 0) + 1
    raw_prior_pending = config.get("pending_masked_columns")
    prior_pending = (
        raw_prior_pending if config.get("mask_rebuild_pending") is True and isinstance(raw_prior_pending, list) else []
    )
    previous_folded = {fold_column_name(c) for c in (previous_masked_columns or []) if isinstance(c, str)}
    new_list = [c for c in (new_masked_columns or []) if isinstance(c, str)]
    new_folded = {fold_column_name(c) for c in new_list}
    pending_folded = {fold_column_name(c) for c in prior_pending if isinstance(c, str)} & new_folded
    pending_folded |= new_folded - previous_folded
    pending_columns = [c for c in new_list if fold_column_name(c) in pending_folded]
    config["pending_masked_columns"] = pending_columns
    retained_ids = list(dict.fromkeys(retained_table_ids))
    if retained_ids and pending_columns:
        raw_by_table = config.get("history_pending_masks_by_table_id")
        by_table: dict[str, list[str]] = (
            {
                key: [c for c in value if isinstance(c, str)]
                for key, value in raw_by_table.items()
                if isinstance(key, str) and isinstance(value, list)
            }
            if isinstance(raw_by_table, dict)
            else {}
        )
        for table_id in retained_ids:
            table_key = str(table_id)
            by_table[table_key] = list(dict.fromkeys([*by_table.get(table_key, []), *pending_columns]))
        config["history_pending_masks_by_table_id"] = by_table
    config["mask_rebuild_pending"] = True
    config["materialization_invalidated_at"] = dt.datetime.now(dt.UTC).isoformat()


def _stage_mask_rebuild(
    config: dict[str, Any],
    *,
    previous_masked_columns: Iterable[str] | None = None,
    new_masked_columns: Iterable[str] | None = None,
    retained_table_ids: Iterable[uuid.UUID] = (),
) -> None:
    config["reset_pipeline"] = True
    _bump_mask_rebuild_generation(
        config,
        previous_masked_columns=previous_masked_columns,
        new_masked_columns=new_masked_columns,
        retained_table_ids=retained_table_ids,
    )


def _stage_disabled_cdc_mask_snapshot(
    config: dict[str, Any],
    *,
    previous_masked_columns: Iterable[str] | None = None,
    new_masked_columns: Iterable[str] | None = None,
    retained_table_ids: Iterable[uuid.UUID] = (),
) -> None:
    config["cdc_mode"] = "snapshot"
    config["reset_pipeline"] = True
    _bump_mask_rebuild_generation(
        config,
        previous_masked_columns=previous_masked_columns,
        new_masked_columns=new_masked_columns,
        retained_table_ids=retained_table_ids,
    )
    config.pop(CDC_SNAPSHOT_LANE_KEY, None)
    config.pop(CDC_RESET_PENDING_KEY, None)


def _stage_handed_over_mask_reset(
    config: dict[str, Any],
    *,
    previous_masked_columns: Iterable[str] | None = None,
    new_masked_columns: Iterable[str] | None = None,
    retained_table_ids: Iterable[uuid.UUID] = (),
) -> None:
    stage_handed_over_reset(config)
    _bump_mask_rebuild_generation(
        config,
        previous_masked_columns=previous_masked_columns,
        new_masked_columns=new_masked_columns,
        retained_table_ids=retained_table_ids,
    )


def _validate_masked_columns(
    instance: ExternalDataSchema, validated_data: dict[str, Any], data: dict[str, Any]
) -> bool:
    """Reject a mask the sync cannot honor. Returns whether the request changes the masked set."""
    mask_in_request = "masked_columns" in validated_data
    masked_columns = (validated_data["masked_columns"] if mask_in_request else instance.masked_columns) or []

    # Also checked when only the key or the cursor moves, so neither can land on a masked column.
    if masked_columns and (mask_in_request or "primary_key_columns" in data or "incremental_field" in data):
        metadata_columns = (instance.schema_metadata or {}).get("columns")
        source_columns: list[str] = [
            name
            for column in (metadata_columns if isinstance(metadata_columns, list) else [])
            if isinstance(column, dict) and isinstance(name := column.get("name"), str)
        ]
        synced_columns = (
            [column["name"] for column in instance.table.get_user_facing_columns(raw_names=True)]
            if instance.table is not None
            else []
        )
        # Non-SQL sources record no column metadata, so their synced columns are the known ones.
        if not source_columns:
            source_columns = synced_columns
        # Some sources record their columns after normalization, so the metadata can list an alias too.
        aliases = collision_alias_masked_columns(masked_columns, [*source_columns, *synced_columns])
        if aliases:
            raise ValidationError(
                f"Can't mask {sorted(aliases)}: the column was renamed because two source columns share its "
                "name. Rename one of the source columns, then mask it."
            )
        declared_required = list(connector_declared_required_columns(instance.source.source_type, instance.name))
        primary_key_columns = [
            *(data.get("primary_key_columns") or []),
            *(instance.primary_key_columns or []),
            *declared_required,
        ]
        # Without a stored key, a sync merges and partitions on `id` when the table has one.
        if not primary_key_columns:
            primary_key_columns = [name for name in source_columns if name.lower() == "id"][:1]
        # The stored key and cursor count too: an update can leave them in place, for example when a
        # CDC table ignores the incremental field in the request. A full-refresh table keeps the cursor
        # of an earlier sync method in its settings, but reads no cursor.
        sync_type = data.get("sync_type") or instance.sync_type
        stored_cursor = instance.incremental_field if sync_type != ExternalDataSchema.SyncType.FULL_REFRESH else None
        incremental_fields = [data.get("incremental_field"), stored_cursor]
        partition_keys = [*(instance.partitioning_keys or []), *(instance.partitioning_keys_override or [])]
        # A stored mask whose column left the source must not block unrelated edits, so only new masks
        # are checked against the known columns. Every mask is still checked against the keys.
        stored = {fold_column_name(column) for column in instance.masked_columns or []}
        new_masks = [column for column in masked_columns if fold_column_name(column) not in stored]
        error = (
            masked_columns_error(
                new_masks,
                source_type=instance.source.source_type,
                is_direct_query=instance.source.is_direct_query,
                source_columns=source_columns,
                primary_key_columns=primary_key_columns,
                incremental_fields=incremental_fields,
                partition_keys=partition_keys,
            )
            if new_masks
            else None
        ) or masked_key_conflict_error(masked_columns, primary_key_columns, incremental_fields, partition_keys)
        if not error and mask_in_request:
            error = revenue_analytics_masked_columns_error(
                masked_columns, revenue_analytics_protected_columns(instance)
            )
        if error:
            raise ValidationError(error)
        if mask_in_request:
            masked_columns = canonical_masked_columns(masked_columns, source_columns)
            validated_data["masked_columns"] = masked_columns

    # An omitted field is unchanged. Without this, any other edit to a masked table would read as
    # "remove every mask" and start a full resync.
    if not mask_in_request:
        return False
    changed = {fold_column_name(column) for column in (instance.masked_columns or [])} != {
        fold_column_name(column) for column in masked_columns
    }
    if not changed:
        return False
    # A mask change rebuilds the table from the source. A webhook table keeps its rows through a
    # reset, because the source cannot send them again, so the old values would stay as they are.
    if instance.is_webhook and instance.table is not None:
        raise ValidationError(
            "Can't change masked columns on a synced webhook table, because its data can't be fetched "
            "again from the source. Delete and recreate the table to change masking."
        )
    if is_any_external_data_schema_paused(instance.team_id):
        raise ValidationError(
            "Monthly sync limit reached. Please increase your billing limit before changing "
            "masked columns, because the change needs a full resync."
        )
    return True


def _refuse_reserved_columns(
    instance: ExternalDataSchema,
    *,
    previous_mode: str | None,
    previous_enabled_columns: list[str] | None,
    previous_primary_keys: list[str] | None,
    new_mode: str | None,
    new_enabled_columns: list[str] | None,
    new_primary_keys: list[str] | None,
    resulting_config: dict[str, Any],
    kept_history: bool,
    captures: bool,
) -> None:
    """Capture and the history table write their own columns next to the source's, so a synced source
    column that loads under one of those names fails the sync. Only a collision this request adds is
    refused, so a table that already has one can still be edited or switched back.

    Pins the naming the columns were checked against on `resulting_config`, so a later flag change cannot
    refuse a column this request accepted."""
    history = None
    resolved = None
    if is_history_table_mode(new_mode) or is_history_table_mode(previous_mode):
        try:
            history = resolved = (
                history_naming_unless_taken(instance) if captures else incremental_history_naming_unless_taken(instance)
            )
        except LegacyHistoryTableError as e:
            raise ValidationError(str(e)) from e
        # Incremental history always needs the `_history` name; a CDC schema keeps its registered table.
        if history is None and is_history_table_mode(new_mode) and (not kept_history or not captures):
            raise ValidationError(
                f"A history table for {instance.name} would share its name with another table of this "
                "source. Choose the consolidated table only for this table."
            )
        # A taken name leaves only the naming a new history table would get.
        history = history or (new_history_naming(instance.source) if captures else HISTORY_NAMING)
    columns = _source_column_names(instance)

    def _reserved(mode: str | None) -> frozenset[str]:
        naming = history if is_history_table_mode(mode) else None
        if captures:
            return reserved_column_names(naming)
        return history_columns(naming) if naming else frozenset()

    taken = reserved_column_collisions(
        columns,
        _reserved(new_mode),
        enabled_columns=new_enabled_columns,
        primary_keys=new_primary_keys,
        incremental_field=instance.incremental_field,
    )
    if taken and (instance.sync_type == ExternalDataSchema.SyncType.CDC or kept_history):
        existing = reserved_column_collisions(
            columns,
            _reserved(previous_mode),
            enabled_columns=previous_enabled_columns,
            primary_keys=previous_primary_keys,
            incremental_field=instance.incremental_field,
        )
        taken = [column for column in taken if column not in existing]
    if taken:
        writer = "Change data capture" if captures else "A history table"
        raise ValidationError(
            f"{writer} can't sync the column {' or '.join(taken)}, because it loads under a name "
            "PostHog writes. Rename the column on your database, leave it out of the synced columns, or change "
            "this table's sync method or output tables."
        )
    if resolved is not None and is_history_table_mode(new_mode) and pinned_history_naming(instance) is None:
        pin_history_naming(resulting_config, resolved)


def schema_display_status(schema: ExternalDataSchema) -> str | None:
    """The user-facing sync status, mapping the two billing-limit statuses to friendly labels.
    Shared by the full and list schema serializers so the labels stay identical."""
    if schema.status == ExternalDataSchema.Status.BILLING_LIMIT_REACHED:
        return "Billing limits"
    if schema.status == ExternalDataSchema.Status.BILLING_LIMIT_TOO_LOW:
        return "Billing limits too low"
    return schema.status


def redact_schema_error(schema: ExternalDataSchema, context: dict[str, Any]) -> str | None:
    if not schema.latest_error:
        return schema.latest_error
    # The source serializer passes its secret values in, so embedded schemas skip a per-schema source lookup.
    secret_values = context.get("error_redaction_values")
    if secret_values is None:
        secret_values = source_helpers.get_error_redaction_values(schema.source)
    return source_helpers.redact_error_message(schema.latest_error, secret_values)


class RowFilterColumnSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Column name to use as `column` in a row filter.")
    data_type = serializers.CharField(help_text="Column type, which decides the format of the filter value.")
    operators = serializers.ListField(
        child=serializers.CharField(), help_text="Operators a row filter on this column may use."
    )


LAST_CHECKED_AT_HELP_TEXT = (
    "When the last successful sync of the source started, including runs that found no new rows. Use this, "
    "not `last_synced_at`, to judge whether a table is stale: `last_synced_at` can stay put while every "
    "run succeeds because the source has nothing new. Null until the first successful sync."
)


def last_checked_at_field() -> serializers.DateTimeField:
    return serializers.DateTimeField(
        source="last_check_started_at", read_only=True, allow_null=True, help_text=LAST_CHECKED_AT_HELP_TEXT
    )


class ExternalDataSchemaSerializer(UserAccessControlSerializerMixin, serializers.ModelSerializer):
    """A schema of an external data source: its sync configuration and the warehouse table it syncs into."""

    table = serializers.SerializerMethodField(read_only=True)
    table_id = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "The id of the warehouse table this schema syncs into. Set before the first sync for a table "
            "the schema already names, such as a migrated one. Null when there is none."
        ),
    )
    pending_self_managed_table = serializers.SerializerMethodField(
        read_only=True,
        help_text="Whether this schema is linked to an existing self-managed table that its first sync will import. "
        "Until then the table keeps reading the original bucket.",
    )
    incremental = serializers.SerializerMethodField(read_only=True)
    status = serializers.SerializerMethodField(read_only=True)
    live_query_unavailable_reason = serializers.SerializerMethodField(
        help_text="Why this table can't be made queryable live without syncing it, or null when it can.",
    )
    sync_type = serializers.ChoiceField(
        choices=ExternalDataSchema.SyncType.choices,
        required=False,
        allow_null=True,
        help_text="Sync strategy: incremental, full_refresh, append, cdc, or xmin.",
    )
    incremental_field = serializers.CharField(
        required=False, allow_null=True, help_text="Column name used to track sync progress."
    )
    incremental_field_type = serializers.ChoiceField(
        choices=[(e.value, e.value) for e in IncrementalFieldType],
        required=False,
        allow_null=True,
        help_text="Data type of the incremental field.",
    )
    incremental_field_lookback_seconds = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        max_value=5_184_000,  # 60 days — larger windows defeat incremental efficiency
        help_text=(
            "Seconds to subtract from the stored incremental watermark at sync time, so each "
            "incremental run re-reads a rolling overlap window and catches late or backdated rows. "
            "Applies to timestamp/date incremental fields only. The stored watermark is unchanged. "
            "Maximum 5184000 (60 days)."
        ),
    )
    sync_frequency = SyncFrequencyField(required=False, allow_null=True)
    sync_time_of_day = serializers.TimeField(
        required=False, allow_null=True, help_text="UTC time of day to run the sync (HH:MM:SS)."
    )
    full_refresh_interval_days = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=MAX_FULL_REFRESH_INTERVAL_DAYS,
        help_text=(
            "Days between scheduled full refreshes, from 1 to 90, or null for none. A full refresh wipes the "
            "table and re-imports every row, so rows deleted at the source are removed. It runs on the first "
            "scheduled sync once the interval has passed, counted from when it was saved or from the last full "
            "resync (or, when full_refresh_time_of_day is set, from the slot of that time the last refresh served), "
            "and can start up to an hour early. Queries keep returning the current rows until a full "
            "refresh finishes, and workflows and destinations that run on new rows of the table run again for "
            "every row. Available "
            "for incremental, append, and xmin syncs only, and never shorter than the sync frequency."
        ),
    )
    full_refresh_time_of_day = serializers.TimeField(
        required=False, allow_null=True, help_text=FULL_REFRESH_TIME_OF_DAY_HELP_TEXT
    )
    primary_key_columns = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
        help_text="Column names for primary key deduplication.",
    )
    cdc_table_mode = serializers.ChoiceField(
        choices=["consolidated", "cdc_only", "both"],
        required=False,
        allow_null=True,
        help_text="For CDC syncs: consolidated, cdc_only, or both.",
    )
    copy_access_rules_to_history = serializers.BooleanField(
        required=False,
        write_only=True,
        help_text="When the table keeps history after this update, replace the history table's access rules with "
        "the table's own rules. If the history table doesn't exist yet, the rules are copied when its first "
        "snapshot loads. Requires the right to manage access to both tables.",
    )
    incremental_sync_blocked = serializers.ChoiceField(
        choices=IncrementalSyncBlockedReason.choices,
        read_only=True,
        allow_null=True,
        help_text=(
            "Why the last sync run could not merge rows for this table, or `null` when no such failure "
            "is current, which includes a run that failed for another reason. A blocked table is "
            "disabled, and the resolution differs by reason. "
            "`missing_primary_key`: no key to merge on, so set `primary_key_columns` to a unique "
            "key, which is accepted because none was set before. `duplicate_primary_key`: the key "
            "in use does not identify one row, and that key cannot be swapped once data has synced, "
            "so either remove the duplicates at the source and set `should_sync` to true, or delete "
            "the synced data before setting a different key. Either reason also accepts a different "
            "`sync_type`: `append` is only safe for insert-only tables, because updated rows arrive "
            "again as duplicates, and `full_refresh` re-reads the whole table on every sync and "
            "bills every row. This reports the last run's failure, so it clears once a run succeeds "
            "or fails for another reason, not when an update lands."
        ),
    )
    last_checked_at = last_checked_at_field()
    webhook_not_registered = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "Whether this table uses webhook sync, but its source has no enabled webhook. Such a table "
            "gets no webhook updates. Each sync polls the source API instead, which is slower and can read "
            "the whole table. Set up the webhook on the source, or change `sync_type`."
        ),
    )
    webhook_issue = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "Why this webhook-sync table gets no webhook rows, or null when nothing stops them. `not_registered`: the "
            "source has no enabled webhook. `missing_inputs`: the webhook lacks a required setting such as its signing "
            "secret, so it drops every delivery. `not_routed`: the webhook has no route for this table, so it drops "
            "the table's events. Fix the last two from the source's webhook setup (`external-data-sources-webhook-info"
            "-retrieve` lists the missing inputs; creating the webhook again adds the route)."
        ),
    )
    enabled_columns = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False),
        required=False,
        allow_null=True,
        help_text=(
            "Names of source columns to sync. `null` (default) syncs all columns. "
            "Primary-key columns and the active incremental field are always retained, "
            "even if not listed here."
        ),
    )
    masked_columns = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False),
        required=False,
        allow_null=True,
        help_text=(
            "Names of source columns whose values are replaced with a deterministic one-way digest at "
            "sync time, for sensitive data such as passwords or PII. `null` (default) masks nothing. "
            "Primary-key, partition and incremental columns can't be masked, and direct query "
            "sources don't support masking. Any change to this list starts a full resync of the table "
            "(CDC tables take a new snapshot), or stages it until syncing is turned on. A synced "
            "webhook table can't change its masked columns, because its data can't be fetched again."
        ),
    )
    row_filters = RowFiltersField(
        required=False,
        allow_null=True,
        help_text=(
            "Predicates ANDed onto the source query so only matching rows sync. Each is "
            "`{column, operator, value}`; `null`/empty (default) syncs all rows. The operator "
            'must be one of `> >= < <= = != IN "NOT IN"` and the value must match the column\'s '
            "type (for `IN`/`NOT IN`, a comma-separated list like `1, 2, 3` or `'a','b'`). "
            "Applied on the next sync — not retroactive to already-synced rows."
        ),
    )
    row_filter_columns = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "Columns a row filter on this schema may use, with the operators each accepts. `null` means "
            "any column in `available_columns` with any operator, which is the case for SQL sources. "
            "A list means the source can filter on these columns only; an empty list means this "
            "schema accepts no row filter."
        ),
    )
    resync_history_limit_days = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "How many days back a resync of this schema re-imports, or `null` when a resync restores all "
            "the history the source has. A resync deletes the table first, so rows older than this "
            "window are lost."
        ),
    )
    api_version = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=128,
        help_text=(
            "Vendor API version override for this schema. `null` (default) syncs on the source's "
            "pinned version. Must be one of the source type's supported versions. User-managed: "
            "version-migration tooling never changes it. Not available for webhook-sync schemas."
        ),
    )
    api_version_deprecation = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "Set when this schema's version override is deprecated by the vendor; null when there "
            "is no override or it is not deprecated. The source-level field covers the source pin."
        ),
    )
    available_columns = serializers.SerializerMethodField(
        read_only=True,
        help_text="Column metadata (name, data type, nullable) for this schema. For SQL sources this is the "
        "source-side schema discovered via `refresh_schemas`; for other sources (and once synced) it falls back "
        "to the synced table's columns. Empty only before the first successful sync/refresh.",
    )
    revenue_analytics_protected_columns = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "Raw column names that must stay synced and unmasked while Revenue Analytics is enabled on this source."
        ),
    )
    required_columns = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "Raw column names the worker always retains during sync (saved keys, incremental cursor, "
            "partition keys, connector-declared keys, and Revenue Analytics dependencies)."
        ),
    )
    source_column_metadata_available = serializers.SerializerMethodField(
        read_only=True,
        help_text="Whether exact source-side column metadata is available for safe source-query projection.",
    )
    history_table_name = serializers.SerializerMethodField(
        read_only=True,
        help_text="Name of the history table that keeps every version of each row, or `null` when the table "
        "keeps no history. A history table created before `_history` names existed keeps its `_cdc` name.",
    )
    drop_history_table = serializers.BooleanField(
        write_only=True,
        required=False,
        help_text=(
            "For CDC syncs: set to true with a change that stops writing the history table, such as "
            "`cdc_table_mode` from `both` or `cdc_only` to `consolidated`, or a `sync_type` other than `cdc`, "
            "to delete the history table and every past row version in it. This cannot be undone. Refused "
            "while a sync of the table is still running. Omit it, or send false, to keep the history table."
        ),
    )
    registered_history_table_name = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "Name of the history table registered for this schema, whether or not its mode still writes it, "
            "or `null` when none is registered. One the schema no longer writes can be removed with the "
            "`history_table` delete endpoint. Populated on the single-schema retrieve and update endpoints, "
            "`null` elsewhere. After an update that sent `drop_history_table` to stop writing history, a name "
            "means the history table was kept, for example because a sync started meanwhile. An update that "
            "adds a mask with `drop_history_table` keeps the table and its access rules, and deletes only its "
            "contents."
        ),
    )
    # `source` shadows DRF's reserved `Field.source` attribute, so mypy flags the assignment;
    # the runtime behaviour (a read-only SerializerMethodField backed by get_source) is correct.
    source = serializers.SerializerMethodField(  # type: ignore[assignment]
        read_only=True,
        help_text="Lightweight parent-source summary (id, source_type, access_method, column-selection support, "
        "the requesting user's access level). Only populated on the single-schema retrieve endpoint — `null` "
        "elsewhere — so read-only views can render without fetching the full source and all its schemas.",
    )

    class Meta:
        model = ExternalDataSchema

        fields = [
            "id",
            "name",
            "label",
            "table",
            "table_id",
            "should_sync",
            "live_query_enabled",
            "live_query_unavailable_reason",
            "last_synced_at",
            "last_checked_at",
            "latest_error",
            "incremental",
            "status",
            "pending_self_managed_table",
            "sync_type",
            "incremental_field",
            "incremental_field_type",
            "incremental_field_lookback_seconds",
            "sync_frequency",
            "sync_time_of_day",
            "full_refresh_interval_days",
            "full_refresh_time_of_day",
            "next_full_refresh_at",
            "description",
            "primary_key_columns",
            "cdc_table_mode",
            "copy_access_rules_to_history",
            "incremental_sync_blocked",
            "webhook_not_registered",
            "webhook_issue",
            "enabled_columns",
            "masked_columns",
            "row_filters",
            "row_filter_columns",
            "resync_history_limit_days",
            "available_columns",
            "revenue_analytics_protected_columns",
            "required_columns",
            "source_column_metadata_available",
            "history_table_name",
            "drop_history_table",
            "registered_history_table_name",
            "source",
            "api_version",
            "api_version_deprecation",
            "user_access_level",
        ]

        read_only_fields = [
            "id",
            "name",
            "label",
            "table",
            "table_id",
            "last_synced_at",
            "last_checked_at",
            "latest_error",
            "status",
            "pending_self_managed_table",
            "live_query_unavailable_reason",
            "incremental_sync_blocked",
            "webhook_not_registered",
            "webhook_issue",
            "next_full_refresh_at",
            "description",
            "row_filter_columns",
            "resync_history_limit_days",
            "available_columns",
            "revenue_analytics_protected_columns",
            "required_columns",
            "source_column_metadata_available",
            "history_table_name",
            "registered_history_table_name",
            "source",
            "api_version_deprecation",
            "user_access_level",
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_history_table_name(self, schema: ExternalDataSchema) -> str | None:
        return history_table_name(schema)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_registered_history_table_name(self, schema: ExternalDataSchema) -> str | None:
        if not self.context.get("include_history_table"):
            return None
        table = registered_history_table(schema)
        return table.name if table is not None else None

    @extend_schema_field(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "hogql_name": {"type": "string", "nullable": True},
                    "data_type": {"type": "string"},
                    "is_nullable": {"type": "boolean"},
                    "sensitivity": SENSITIVITY_SCHEMA,
                },
                "required": ["name"],
            },
        }
    )
    def get_available_columns(self, schema: ExternalDataSchema) -> list[dict[str, Any]]:
        table = schema.table
        table_name_without_prefix = (
            table.table_name_without_prefix()
            if table is not None
            else f"{schema.source.source_type.lower()}_{schema.name.lower()}"
        )
        hogql_by_raw = get_hogql_column_name_mapping(table_name_without_prefix)
        snapshot = _schema_snapshot_mapping(schema)
        storage_to_source = snapshot.column_source_names or {}
        ambiguous_storage = snapshot.ambiguous_storage_columns
        source_to_storage: dict[str, str] = {}
        for storage_name, source_name in storage_to_source.items():
            if storage_name not in ambiguous_storage:
                source_to_storage.setdefault(source_name, storage_name)

        def _with_hogql_name(entry: dict[str, Any], *, storage_name: str | None = None) -> dict[str, Any]:
            mapped = hogql_by_raw.get(entry["name"]) or storage_name or source_to_storage.get(entry["name"])
            if mapped and mapped != entry["name"]:
                return {**entry, "hogql_name": mapped}
            return entry

        metadata = schema.schema_metadata or {}
        columns = metadata.get("columns") if isinstance(metadata, dict) else None
        if isinstance(columns, list):
            uses_aliases = metadata_uses_storage_aliases(
                metadata if isinstance(metadata, dict) else None, snapshot.column_source_names
            )
            sql_columns: list[dict[str, Any]] = []
            seen_names: set[str] = set()
            for column in columns:
                if not isinstance(column, dict):
                    continue
                raw_name = column.get("name")
                if not isinstance(raw_name, str):
                    continue
                label_storage: str | None
                if uses_aliases:
                    if raw_name in ambiguous_storage:
                        continue
                    source_name = storage_to_source.get(raw_name, raw_name)
                    label_storage = raw_name if raw_name != source_name else None
                else:
                    source_name = raw_name
                    raw_storage = column.get("storage_name")
                    label_storage = raw_storage if isinstance(raw_storage, str) and raw_storage != source_name else None
                if source_name in seen_names:
                    continue
                seen_names.add(source_name)
                sql_columns.append(
                    _with_hogql_name(
                        {
                            "name": source_name,
                            "data_type": column.get("data_type"),
                            "is_nullable": column.get("is_nullable"),
                            "sensitivity": classify_column_sensitivity(source_name, column.get("data_type")),
                        },
                        storage_name=label_storage,
                    )
                )
            if sql_columns:
                return sql_columns
        # `schema_metadata` is only written on source creation and explicit schema reload
        # (`refresh_schemas`) — never by background schema discovery or the data sync, and never for
        # non-SQL sources. So it's empty for non-SQL sources and for SQL schemas discovered/added later
        # or not yet reloaded. Fall back to the synced table's universal column store so the Descriptions
        # UI can still list columns (and surface their existing annotations) and let users edit them.
        fallback_columns: list[dict[str, Any]] = []
        seen_fallback: set[str] = set()
        for column in table.get_user_facing_columns(raw_names=True) if table is not None else []:
            storage_name = column["name"]
            if storage_name in ambiguous_storage:
                continue
            source_name = storage_to_source.get(storage_name, storage_name)
            if source_name in seen_fallback:
                continue
            seen_fallback.add(source_name)
            fallback_columns.append(
                _with_hogql_name(
                    {
                        **column,
                        "name": source_name,
                        "sensitivity": classify_column_sensitivity(source_name, column.get("data_type")),
                    },
                    storage_name=storage_name if storage_name != source_name else None,
                )
            )
        return fallback_columns

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_revenue_analytics_protected_columns(self, schema: ExternalDataSchema) -> list[str]:
        return revenue_analytics_protected_columns(schema)

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_required_columns(self, schema: ExternalDataSchema) -> list[str]:
        return schema_required_columns(schema)

    def get_source_column_metadata_available(self, schema: ExternalDataSchema) -> bool:
        metadata = schema.schema_metadata or {}
        return isinstance(metadata.get("columns"), list) if isinstance(metadata, dict) else False

    @extend_schema_field(
        {
            "type": "object",
            "nullable": True,
            "properties": {
                "id": {"type": "string"},
                "source_type": {"type": "string"},
                "access_method": {"type": "string"},
                "direct_query_enabled": {"type": "boolean"},
                "supports_column_selection": {"type": "boolean"},
                "supports_row_filters": {"type": "boolean"},
                "requires_exact_column_metadata": {"type": "boolean"},
                "user_access_level": {"type": "string", "nullable": True},
                "api_version": {"type": "string", "nullable": True},
                "supported_api_versions": {"type": "array", "items": {"type": "string"}},
                "file_name": {"type": "string", "nullable": True},
                "supports_table_discovery": {"type": "boolean"},
            },
        }
    )
    def get_source(self, schema: ExternalDataSchema) -> dict[str, Any] | None:
        # Gated to the retrieve action (via `include_source` context) so the source endpoint's
        # nested schema serialization and the schema `list` don't pay for the SourceRegistry lookup.
        if not self.context.get("include_source"):
            return None
        source = schema.source
        user_access_level = None
        view = self.context.get("view")
        user_access_control = getattr(view, "user_access_control", None)
        if user_access_control is not None:
            user_access_level = user_access_control.get_user_access_level(source)
        try:
            source_impl = SourceRegistry.get_source(source.source_type)
            # The version the schema falls back to without an override, and the picker's options.
            source_api_version: str | None = source_impl.resolve_api_version(source.api_version)
            supported_api_versions = list(source_impl.supported_versions)
            file_name = source_impl.uploaded_file_name(source)
        except ValueError:
            source_api_version = None
            supported_api_versions = []
            file_name = None
        return {
            "id": str(source.id),
            "source_type": source.source_type,
            # The schema page hides sync-history UI for direct-query sources, which have no jobs.
            "access_method": source.access_method,
            # The schema page offers the live query switch only on a synced source that also serves live queries.
            "direct_query_enabled": source.direct_query_enabled,
            "supports_column_selection": source_supports_column_selection(source.source_type),
            "supports_row_filters": source_supports_row_filters(source.source_type),
            "requires_exact_column_metadata": source_requires_exact_column_metadata(source.source_type),
            "user_access_level": user_access_level,
            "api_version": source_api_version,
            "supported_api_versions": supported_api_versions,
            "file_name": file_name,
            # A source rooted at a whole bucket refuses schema discovery, so the schema page hides "Pull new schemas".
            "supports_table_discovery": not source.is_self_managed_migration,
        }

    def get_user_access_level(self, schema: ExternalDataSchema) -> str | None:  # type: ignore[override]  # narrows the mixin's Model — DRF always dispatches with this serializer's instance
        # The synced table's access, which itself falls back to the source via RESOURCE_FALLBACK_MAP.
        # Drives the row's sync/delete gating in the UI.
        uac = self.user_access_control
        if uac is None:
            return None
        return uac.get_user_access_level(schema.table or schema.source)

    @extend_schema_field(RowFilterColumnSerializer(many=True, allow_null=True))
    def get_row_filter_columns(self, schema: ExternalDataSchema) -> list[dict[str, Any]] | None:
        columns = source_row_filter_columns(schema.source.source_type, schema.name)
        if columns is None:
            return None
        return [
            {"name": column.name, "data_type": column.data_type, "operators": list(column.operators)}
            for column in columns
        ]

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_resync_history_limit_days(self, schema: ExternalDataSchema) -> int | None:
        return source_resync_history_limit_days(schema.source.source_type, schema.name)

    @extend_schema_field(ExternalDataSourceApiVersionDeprecationSerializer(allow_null=True))
    def get_api_version_deprecation(self, schema: ExternalDataSchema) -> dict[str, Any] | None:
        # Only the schema-level override is judged here; a deprecated source pin surfaces on the
        # source, not on every schema that follows it.
        if not schema.api_version:
            return None
        return api_version_deprecation_payload(schema.source.source_type, schema.api_version)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        instance = cast(Optional[ExternalDataSchema], self.instance)
        if instance is not None and attrs.get("should_sync") is True and not instance.should_sync:
            self._validate_sync_enablement(instance)

        override = attrs["api_version"] if "api_version" in attrs else (instance.api_version if instance else None)
        if override:
            sync_type = attrs.get("sync_type", instance.sync_type if instance else None)
            if sync_type == ExternalDataSchema.SyncType.WEBHOOK:
                raise ValidationError(
                    {
                        "api_version": "API version overrides are not available for webhook-sync schemas — "
                        "webhook payload versions are configured on the source at the vendor."
                    }
                )
            # Membership is enforced only when the override actually changes: existing pins are
            # honored verbatim even if the vendor version was later retired from
            # supported_versions, so full-payload PATCHes (the sources list spreads the GET
            # response back) never 400 on unrelated edits. The viewset 405s POST, so there is
            # no create path to validate.
            if "api_version" in attrs and instance is not None and override != instance.api_version:
                try:
                    source_impl = SourceRegistry.get_source(instance.source.source_type)
                except ValueError:
                    raise ValidationError(
                        {"api_version": "API version overrides are not supported for this source type."}
                    )
                if override not in source_impl.supported_versions:
                    raise ValidationError(
                        {
                            "api_version": f"'{override}' is not a supported {instance.source.source_type} API version. "
                            f"Supported versions: {', '.join(source_impl.supported_versions)}"
                        }
                    )
        return attrs

    def _validate_sync_enablement(self, instance: ExternalDataSchema) -> None:
        source = instance.source
        try:
            source_impl = SourceRegistry.get_source(source.source_type)
        except ValueError:
            return

        try:
            sync_config_error = source_impl.validate_sync_config(
                lambda: source_impl.parse_config(SourceInputsStore.load(source)),
                lambda name: name == instance.name,
            )
        except UnreadableSourceInputsError as error:
            raise ValidationError({"should_sync": UNREADABLE_SOURCE_CONFIG_ERROR}) from error
        if sync_config_error:
            raise ValidationError({"should_sync": sync_config_error})

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_live_query_unavailable_reason(self, schema: ExternalDataSchema) -> str | None:
        return schema_live_query_unavailable_reason(
            schema, row_filters=schema.row_filters, masked_columns=schema.masked_columns
        )

    def get_status(self, schema: ExternalDataSchema) -> str | None:
        return schema_display_status(schema)

    @extend_schema_field(serializers.BooleanField())
    def get_pending_self_managed_table(self, schema: ExternalDataSchema) -> bool:
        ref = self_managed_table_ref(schema)
        return schema.table_id is None and ref is not None and ref.abandon_reason is None

    def get_incremental(self, schema: ExternalDataSchema) -> bool:
        return schema.is_incremental

    @extend_schema_field(serializers.BooleanField())
    def get_webhook_not_registered(self, schema: ExternalDataSchema) -> bool:
        return webhook_not_registered(schema, self.context)

    @extend_schema_field(serializers.ChoiceField(choices=WebhookIssue.choices, allow_null=True))
    def get_webhook_issue(self, schema: ExternalDataSchema) -> WebhookIssue | None:
        return webhook_issue(schema, self.context)

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_table_id(self, schema: ExternalDataSchema) -> uuid.UUID | None:
        return linked_table_id(schema, self.context)

    def get_table(self, schema: ExternalDataSchema) -> Optional[dict]:
        from products.data_warehouse.backend.presentation.views.table import SimpleTableSerializer

        if schema.table is None or schema.table.deleted:
            return None

        if "_active_external_data_schemas" not in schema.table.__dict__:
            by_table = self.context.get("schemas_by_table_id")
            active_schemas = by_table.get(schema.table.id) if isinstance(by_table, dict) else None
            schema.table.__dict__["_active_external_data_schemas"] = (
                active_schemas if active_schemas is not None else ([] if schema.deleted else [schema])
            )

        # Serializing table columns requires the full HogQL Database, which is expensive to build.
        # Callers that don't need columns (e.g. the source list) set include_columns=False so we skip it.
        include_columns = self.context.get("include_columns", True)
        table_context: dict[str, Any] = {"include_columns": include_columns, "team_id": self.context.get("team_id")}
        if include_columns:
            hogql_context = self.context.get("database", None)
            if not hogql_context:
                hogql_context = Database.create_for(
                    team_id=self.context["team_id"],
                    user=cast(User, self.context["request"].user),
                )
            table_context["database"] = hogql_context

        return SimpleTableSerializer(schema.table, context=table_context).data or None

    def to_representation(self, instance: ExternalDataSchema) -> dict:
        ret = super().to_representation(instance)
        try:
            ret["sync_type"] = resolve_sync_type(instance.sync_type)
        except UnsupportedSyncTypeError:
            # Returning None keeps the list and settings pages loading so the user can pick a valid type.
            ret["sync_type"] = None
        ret["sync_frequency"] = sync_frequency_interval_to_sync_frequency(instance.sync_frequency_interval)
        ret["sync_time_of_day"] = (
            self.fields["sync_time_of_day"].to_representation(instance.sync_time_of_day)
            if instance.sync_time_of_day
            else None
        )
        ret["incremental_field"] = (
            instance.sync_type_config.get("incremental_field") if instance.sync_type_config else None
        )
        ret["incremental_field_type"] = (
            instance.sync_type_config.get("incremental_field_type") if instance.sync_type_config else None
        )
        ret["incremental_field_lookback_seconds"] = instance.incremental_field_lookback_seconds
        ret["primary_key_columns"] = instance.primary_key_columns
        # A schema that left CDC still stores the mode it had there.
        ret["cdc_table_mode"] = (
            instance.cdc_table_mode
            if instance.sync_type == ExternalDataSchema.SyncType.CDC or instance.keeps_history
            else "consolidated"
        )
        ret["latest_error"] = redact_schema_error(instance, self.context)
        if ret.get("enabled_columns") is not None:
            ret["enabled_columns"] = _resolved_saved_enabled_columns(instance)
        return ret

    def _run_temporal_side_effect(self, callback: Callable[[], None]) -> None:
        post_commit_actions = self.context.get("post_commit_actions")
        if isinstance(post_commit_actions, list):
            post_commit_actions.append(callback)
            return

        callback()

    def _save_merging_sync_type_config(
        self,
        instance: ExternalDataSchema,
        validated_data: dict[str, Any],
        original_sync_type_config: dict[str, Any],
        mutate_locked_config: Callable[[dict[str, Any], ExternalDataSchema], None] | None = None,
    ) -> ExternalDataSchema:
        """Persist the update onto a freshly-locked row, writing only the fields this request changed.

        super().update() does a full-instance save: every column goes back to the value it held in the
        copy loaded at the start of the request. A PATCH that carries one field therefore reverts every
        field anything else wrote in between — a concurrent CDC extract activity's sync_type_config keys
        (cdc_last_log_position, cdc_snapshot_lane, cdc_mode), or the table_id, status, last_synced_at
        and initial_sync_complete that `delete_table()` clears. sync_type_config additionally merges,
        because two writers own different keys of the same column. The lock is held across the save so
        nothing interleaves.
        """
        intended = instance.sync_type_config or {}
        changed = {
            key: value
            for key, value in intended.items()
            if key not in original_sync_type_config or original_sync_type_config[key] != value
        }
        removed = [key for key in original_sync_type_config if key not in intended]
        with transaction.atomic():
            locked_source: ExternalDataSource | None = None
            if "enabled_columns" in validated_data or "masked_columns" in validated_data:
                # Lock parent source before schema (same order as `revenue_analytics_config`) so
                # concurrent Revenue Analytics toggles and column edits cannot both commit a conflict.
                locked_source = ExternalDataSource.objects.select_for_update(of=("self",)).get(pk=instance.source_id)
            locked = ExternalDataSchema.objects.select_for_update().get(pk=instance.pk)
            if (
                validated_data.get("live_query_enabled") is True
                and not locked.live_query_enabled
                and locked.table_id != instance.table_id
            ):
                # The table changed after the request was checked, e.g. a concurrent data delete took its access rules.
                raise ValidationError(
                    {"live_query_enabled": "This table changed while saving. Reload the page and try again."}
                )
            if "masked_columns" in validated_data and locked.masked_columns != instance.masked_columns:
                # A concurrent edit changed masks after this request computed its diff/rebuild plan.
                raise ValidationError(
                    {"masked_columns": "Masked columns changed while saving. Reload the page and try again."}
                )
            if "enabled_columns" in validated_data and (
                locked.enabled_columns != instance.enabled_columns
                or (locked.sync_type_config or {}).get("enabled_columns_are_source_names")
                != original_sync_type_config.get("enabled_columns_are_source_names")
            ):
                raise ValidationError(
                    {"enabled_columns": "Selected columns changed while saving. Reload the page and try again."}
                )
            if locked_source is not None and locked_source.is_revenue_analytics_enabled:
                ra_required = revenue_analytics_required_columns(
                    locked_source.source_type, locked.name, revenue_analytics_enabled=True
                )
                if ra_required:
                    metadata = locked.schema_metadata or {}
                    meta_cols = metadata.get("columns") if isinstance(metadata, dict) else None
                    known_for_ra: set[str] = (
                        {col["name"] for col in meta_cols if isinstance(col, dict) and isinstance(col.get("name"), str)}
                        if isinstance(meta_cols, list)
                        else set()
                    )
                    if not known_for_ra and locked.table is not None:
                        known_for_ra = {
                            column["name"] for column in locked.table.get_user_facing_columns(raw_names=True)
                        }
                    if "enabled_columns" in validated_data and validated_data["enabled_columns"] is not None:
                        if ra_error := revenue_analytics_excluded_columns_error(
                            validated_data["enabled_columns"], ra_required, known_for_ra
                        ):
                            raise ValidationError(ra_error)
                    if validated_data.get("masked_columns"):
                        if ra_mask_error := revenue_analytics_masked_columns_error(
                            validated_data["masked_columns"], ra_required
                        ):
                            raise ValidationError(ra_mask_error)
            merged = locked.sync_type_config or {}
            merged.update(changed)
            for key in removed:
                merged.pop(key, None)
            if mutate_locked_config is not None:
                mutate_locked_config(merged, locked)
            validated_data["sync_type_config"] = merged
            # Apply to the locked row rather than the request's copy. The copy still holds whatever
            # the other writer replaced, and activity logging diffs the stored row against the
            # instance it saves, so saving the copy logs a reversal that never reached the database.
            for attr, value in validated_data.items():
                setattr(locked, attr, value)
            locked.save(update_fields=_concrete_field_names(validated_data))
            return locked

    def update(self, instance: ExternalDataSchema, validated_data: dict[str, Any]) -> ExternalDataSchema:
        data = self.initial_data if isinstance(self.initial_data, dict) else {}

        # Each scheduled run of such a table would bill the same rows again.
        if validated_data.get("should_sync") is True and source_syncs_on_demand(instance.source.source_type):
            raise ValidationError({"should_sync": ON_DEMAND_SYNC_ERROR})

        if validated_data.get("live_query_enabled") is True and not instance.live_query_enabled:
            if reason := schema_live_query_unavailable_reason(
                instance,
                row_filters=validated_data.get("row_filters", instance.row_filters),
                masked_columns=validated_data.get("masked_columns", instance.masked_columns),
            ):
                raise ValidationError({"live_query_enabled": reason})
        elif instance.live_query_enabled and (
            validated_data.get("row_filters") or validated_data.get("masked_columns")
        ):
            # A live query can't apply row filters or masks, so the table leaves live queries instead of keeping a hidden flag.
            validated_data["live_query_enabled"] = False

        # Capture the previous cdc_table_mode before any mutation so the post-save hook below can decide
        # whether the change adds a new physical write target (and therefore needs a re-snapshot).
        previous_cdc_table_mode = instance.cdc_table_mode
        history_mode_before = previous_cdc_table_mode if instance.keeps_history else None

        api_version_changed = "api_version" in validated_data and validated_data["api_version"] != instance.api_version

        # Snapshot sync_type_config before the branches below mutate it in place. The terminal save
        # diffs against this to persist only the keys this request changed. Shallow is enough: the
        # branches replace top-level keys (they never mutate a nested value in place), so a key is
        # "changed" iff its top-level value differs.
        original_sync_type_config = dict(instance.sync_type_config or {})

        # Refuse cdc_table_mode transitions that would kick a re-snapshot when the team is over its
        # monthly sync billing limit. Checked here (pre-save) so we don't end up with the new mode
        # persisted but no resnapshot triggered. Mirrors the gate in `resync` / `reload`.
        if (
            instance.sync_type == ExternalDataSchema.SyncType.CDC
            and "cdc_table_mode" in data
            and _cdc_table_mode_change_needs_resnapshot(previous_cdc_table_mode, data.get("cdc_table_mode"))
            and is_any_external_data_schema_paused(instance.team_id)
        ):
            raise ValidationError(
                "Monthly sync limit reached. Please increase your billing limit before changing "
                "the CDC table mode — a full re-snapshot would be required."
            )

        # Pop non-model fields from validated_data so super().update() doesn't try to set them
        validated_data.pop("sync_type", None)
        # The validated value is canonical; the raw payload can carry a synonym such as "daily".
        sync_frequency = validated_data.pop("sync_frequency", None)
        validated_data.pop("sync_time_of_day", None)
        validated_data.pop("incremental_field", None)
        validated_data.pop("incremental_field_type", None)
        validated_data.pop("incremental_field_lookback_seconds", None)
        validated_data.pop("primary_key_columns", None)
        validated_data.pop("cdc_table_mode", None)
        copy_access_rules_to_history = validated_data.pop("copy_access_rules_to_history", False)
        request = self.context.get("request")
        if copy_access_rules_to_history:
            # Checked before the save, so a refused copy leaves the schema unchanged.
            if request is None or not isinstance(request.user, User):
                raise PermissionDenied(HISTORY_ACCESS_RULES_NOT_ALLOWED_MESSAGE)
            # The copy writes access rules, which a token may only do with the scope the rules endpoint requires.
            if scopes_caller_lacks(request, ["access_control:write"]):
                raise PermissionDenied("Copying access rules requires the access_control:write scope.")
            try:
                check_access_rules_copy(instance, request.user)
            except HistoryAccessRulesNotAllowedError as e:
                raise PermissionDenied(str(e))
            except InvalidObjectAccessControlError as e:
                raise ValidationError({"copy_access_rules_to_history": str(e)})
        drop_history = validated_data.pop("drop_history_table", False)

        # Resolve any legacy alias-based saved selection before comparing against the incoming exact
        # source names, so switching e.g. legacy storage alias `email` (source `Email`) to exact
        # source column `email` still triggers projection pruning and invalidation.
        previous_enabled_columns = _resolved_saved_enabled_columns(instance)
        enabled_columns_changed = "enabled_columns" in validated_data and (
            validated_data["enabled_columns"] != previous_enabled_columns
            or validated_data["enabled_columns"] != instance.enabled_columns
        )

        if "enabled_columns" in validated_data:
            enabled_columns = validated_data["enabled_columns"]
            if enabled_columns is not None:
                if not source_supports_column_selection(instance.source.source_type):
                    raise ValidationError("Column selection is not supported for this source type.")
                if not isinstance(enabled_columns, list) or not all(isinstance(c, str) for c in enabled_columns):
                    raise ValidationError("enabled_columns must be a list of column-name strings or null.")
                if not enabled_columns:
                    raise ValidationError(
                        "Select at least one column to sync, or set enabled_columns to null to sync all columns."
                    )
                snapshot = _schema_snapshot_mapping(instance)
                metadata = instance.schema_metadata if isinstance(instance.schema_metadata, dict) else None
                known = set(
                    canonical_source_column_names(
                        metadata, snapshot.column_source_names, snapshot.ambiguous_storage_columns
                    )
                )
                resolved_input = resolve_column_selection_to_source_names(
                    enabled_columns,
                    column_source_names=snapshot.column_source_names,
                    known_source_columns=known,
                    ambiguous_storage_columns=snapshot.ambiguous_storage_columns,
                    selection_uses_storage_aliases=False,
                )
                if resolved_input.rejected_ambiguous:
                    raise ValidationError(
                        f"Ambiguous columns in enabled_columns: {sorted(resolved_input.rejected_ambiguous)}. "
                        "Select columns using their exact source names."
                    )
                if resolved_input.columns != enabled_columns:
                    enabled_columns = resolved_input.columns
                    validated_data["enabled_columns"] = enabled_columns
                    enabled_columns_changed = (
                        enabled_columns != previous_enabled_columns or enabled_columns != instance.enabled_columns
                    )
                if known:
                    # Discovery keeps a stored column that left the source when dropping it would empty the
                    # selection, and the column picker sends it back unseen. Drop it here, but never save an
                    # empty selection, which would read every column.
                    stored = set(previous_enabled_columns or []) | set(instance.enabled_columns or [])
                    stale = [c for c in enabled_columns if c not in known and c in stored]
                    if stale:
                        enabled_columns = [c for c in enabled_columns if c not in stale]
                        if not enabled_columns:
                            raise ValidationError(
                                f"These columns no longer exist in the source: {', '.join(sorted(stale))}. "
                                "Select at least one column to sync."
                            )
                        validated_data["enabled_columns"] = enabled_columns
                        enabled_columns_changed = (
                            enabled_columns != previous_enabled_columns or enabled_columns != instance.enabled_columns
                        )
                    unknown = [c for c in enabled_columns if c not in known]
                    if unknown:
                        raise ValidationError(
                            f"Unknown columns in enabled_columns: {sorted(unknown)}. "
                            "Run `Pull new schemas` to refresh available columns."
                        )
                elif (
                    enabled_columns_changed
                    and enabled_columns
                    and source_requires_exact_column_metadata(instance.source.source_type)
                ):
                    raise ValidationError(
                        "Column metadata is unavailable. Run `Pull new schemas` before selecting source columns."
                    )
                known_for_ra: set[str] = {name for name in known if isinstance(name, str)}
                if not known_for_ra and instance.table is not None:
                    known_for_ra = {column["name"] for column in instance.table.get_user_facing_columns(raw_names=True)}
                if ra_error := revenue_analytics_excluded_columns_error(
                    enabled_columns, revenue_analytics_protected_columns(instance), known_for_ra
                ):
                    raise ValidationError(ra_error)
                effective_pks = (
                    data.get("primary_key_columns") if "primary_key_columns" in data else instance.primary_key_columns
                )
                effective_inc = (
                    data.get("incremental_field") if "incremental_field" in data else instance.incremental_field
                )
                non_ra_required = schema_required_columns(
                    instance,
                    primary_key_columns=effective_pks if isinstance(effective_pks, list) else None,
                    incremental_field=effective_inc if isinstance(effective_inc, str) else None,
                    use_overrides=True,
                    include_revenue_analytics=False,
                )
                if req_error := required_columns_excluded_error(enabled_columns, non_ra_required, known_for_ra):
                    raise ValidationError(req_error)
            updated_config = dict(validated_data.get("sync_type_config") or instance.sync_type_config or {})
            updated_config["enabled_columns_are_source_names"] = True
            updated_config.pop("legacy_enabled_columns_mapping", None)
            updated_config.pop("legacy_enabled_columns_ambiguous", None)
            instance.sync_type_config = updated_config
            validated_data["sync_type_config"] = updated_config

        masked_columns_changed = _validate_masked_columns(instance, validated_data, data)
        if masked_columns_changed:
            webhook_only_probe = self._probe_webhook_only_schema_cached(instance)
            if webhook_only_probe is True:
                raise ValidationError(WEBHOOK_ONLY_MASKING_ERROR)
            if webhook_only_probe is None:
                raise ValidationError(WEBHOOK_ONLY_MASKING_UNCONFIRMED_ERROR)
        # A masking rebuild leaves the history table's past values readable. Only a CDC table that keeps history
        # reseeds it; elsewhere the request must delete it with `drop_history_table`.
        stored_masks = {fold_column_name(column) for column in instance.masked_columns or []}
        adds_a_mask = masked_columns_changed and any(
            fold_column_name(column) not in stored_masks for column in validated_data.get("masked_columns") or []
        )
        reseeds_history = data.get("sync_type", instance.sync_type) == ExternalDataSchema.SyncType.CDC and (
            is_history_table_mode(data.get("cdc_table_mode", previous_cdc_table_mode))
        )
        masks_rebuild_history = adds_a_mask and not reseeds_history and registered_history_table(instance) is not None
        if masks_rebuild_history and not drop_history:
            raise ValidationError(
                "This table has a history table that keeps the past values of its columns. A new mask can't "
                "hide those values, so masking deletes the history table. Confirm the delete to mask the column."
            )

        # Validate against the schema's columns; raw filters are persisted as-is and re-coerced at sync time.
        if "row_filters" in validated_data and validated_data["row_filters"] is not None:
            # Only sources that push filters into their query (SQL WHERE) can honor them — a
            # saved-but-ignored filter would silently sync unfiltered rows.
            if not source_supports_row_filters(instance.source.source_type):
                raise ValidationError("Row filters are not supported for this source type.")
            incoming_sync_type = data.get("sync_type")
            target_is_cdc = (
                incoming_sync_type == ExternalDataSchema.SyncType.CDC if "sync_type" in data else instance.is_cdc
            )
            if reason := unsupported_row_filter_reason(
                is_direct_query=instance.source.is_direct_query, is_cdc=target_is_cdc
            ):
                raise ValidationError(reason)
            try:
                validate_and_coerce_row_filters(
                    validated_data["row_filters"],
                    instance.schema_metadata,
                    source_row_filter_columns(instance.source.source_type, instance.name),
                )
            except RowFilterValidationError as e:
                raise ValidationError(f"Invalid row filter: {e}")

        sync_type = data.get("sync_type")

        if sync_type == ExternalDataSchema.SyncType.CDC:
            # The publication step below skips types without an adapter, so accepting one here would
            # save a `cdc` label that nothing can read a change stream for.
            if not source_type_supports_cdc(instance.source.source_type):
                raise ValidationError(f"CDC is not supported for {instance.source.source_type} sources.")

        # Close the enum-exposure window: `XMIN` is a valid `SyncType` choice, so the field accepts
        # "xmin" the moment the foundation lands. Reject it unless the source is Postgres and the table
        # actually advertises xmin support — otherwise a raw PATCH would persist an xmin schema that
        # silently degrades to full_refresh.
        if sync_type == ExternalDataSchema.SyncType.XMIN:
            if not SourceRegistry.get_source(instance.source.source_type).supports_xmin:
                raise ValidationError("xmin replication is only available for Postgres sources.")
            if self.xmin_check_applies():
                xmin_error = self._xmin_unavailable_error_cached(instance)
                if xmin_error is not None:
                    raise ValidationError(xmin_error)

        # A webhook-mode table that no webhook event feeds never receives a row (e.g. Stripe
        # BalanceTransaction), so a request must not move a table into that state.
        if self._webhook_support_check_applies():
            webhook_support_error = self._webhook_support_error_cached(instance)
            if webhook_support_error is not None:
                raise ValidationError(webhook_support_error)

        # Reject non-webhook sync types for webhook-only schemas (e.g. Stripe Discount —
        # no API list endpoint, so anything other than webhook produces an empty sync).
        if self._webhook_only_check_applies():
            if self._is_webhook_only_schema_cached(instance):
                raise ValidationError(
                    f"{instance.name} can only be synced via webhooks. Pick the Webhook sync method for it."
                )

        # Only update sync_type if it was explicitly provided in the request
        if "sync_type" in data:
            validated_data["sync_type"] = sync_type

        # The sync type the schema will end up with: the new one if the request changes it, else the
        # existing one. Incremental-style config (incremental_field, incremental_field_type,
        # primary_key_columns, lookback) is keyed off this so a PATCH that edits only those fields —
        # without re-sending sync_type — still persists. Previously the whole block below was gated on
        # `sync_type` being in the request, so a bare `{"incremental_field": ...}` PATCH was silently
        # dropped while the 200 response still echoed the submitted value from the in-memory config.
        resulting_sync_type = sync_type if "sync_type" in data else instance.sync_type
        incremental_style_types = (
            ExternalDataSchema.SyncType.INCREMENTAL,
            ExternalDataSchema.SyncType.APPEND,
            ExternalDataSchema.SyncType.WEBHOOK,
        )

        # A bare edit (no sync_type in the request) of sync-config fields on a schema whose sync type
        # can't apply them would otherwise be an unpersisted no-op that still returns 200 — only the
        # incremental-style branch below writes these, and a non-incremental schema falls through it.
        # Reject it so the caller gets a clear error instead of a response that looks applied but isn't.
        # (primary_key_columns is included: CDC/xmin do use it, but only when sync_type is sent, so a
        # bare PK edit on those is dropped just like on full_refresh.)
        if "sync_type" not in data and resulting_sync_type not in incremental_style_types:
            unappliable_fields = [
                field
                for field in (
                    "incremental_field",
                    "incremental_field_type",
                    "incremental_field_lookback_seconds",
                    "primary_key_columns",
                )
                if field in data and data.get(field) is not None
            ]
            if unappliable_fields:
                raise ValidationError(
                    f"{', '.join(unappliable_fields)} cannot be applied to a schema with sync type "
                    f"{resulting_sync_type or 'not set'} on its own. "
                    "Include sync_type in the same request to change the sync type."
                )

        # An incremental sync merges rows on a primary key. A schema saved without one syncs once
        # and then fails on every later run, so the switch is refused rather than accepted and
        # broken at the second sync. `id` counts, because discovery falls back to it.
        # Only the request that makes the table incremental, or edits its key, is judged. A table
        # already incremental keeps taking unrelated edits and a re-enable after a fix at the source.
        switches_to_incremental = (
            resulting_sync_type == ExternalDataSchema.SyncType.INCREMENTAL
            and instance.sync_type != ExternalDataSchema.SyncType.INCREMENTAL
        )
        if switches_to_incremental or (
            resulting_sync_type == ExternalDataSchema.SyncType.INCREMENTAL and "primary_key_columns" in data
        ):
            metadata = instance.schema_metadata or {}
            metadata_columns = metadata.get("columns") if isinstance(metadata, dict) else None
            known_columns = metadata_columns if isinstance(metadata_columns, list) else []
            column_names = {str(column.get("name", "")).lower() for column in known_columns if isinstance(column, dict)}
            # The key this request leaves in force, not the one it replaces: clearing an existing
            # key leaves the same unmergeable table as never setting one.
            requested_keys = data["primary_key_columns"] if "primary_key_columns" in data else None
            merge_keys = requested_keys if "primary_key_columns" in data else instance.primary_key_columns
            # Only for a source that reads keys off the table, and only when the schema's columns
            # are known. A source that declares its key in code never needs one here, and without
            # columns there is nothing to say the table has none; the sync-time guard covers both.
            source_detects_keys = SourceRegistry.get_source(instance.source.source_type).detects_primary_keys
            if source_detects_keys and known_columns and not merge_keys and "id" not in column_names:
                raise ValidationError(
                    f"'{instance.name}' has no primary key to sync incrementally on. "
                    "Choose a primary key for it, or switch it to full table replication."
                )
            # Only the names this request supplies. A key stored against older metadata must not
            # block an edit that leaves it alone.
            unknown_keys = [key for key in (requested_keys or []) if str(key).lower() not in column_names]
            if column_names and unknown_keys:
                raise ValidationError(f"'{instance.name}' has no column named {', '.join(unknown_keys)} to merge on.")

        # An incremental or append sync saves its progress as the latest value of the incremental
        # field. Without a field no run saves progress, so every run reads the full history again.
        # Only a request that switches the sync type, clears the field, or turns the sync on is judged,
        # so a table already in that state still takes other edits, such as a disable. Turning the sync
        # on is judged because source creation saves a disabled table without a field.
        if resulting_sync_type in (ExternalDataSchema.SyncType.INCREMENTAL, ExternalDataSchema.SyncType.APPEND):
            stored_incremental_field = (instance.sync_type_config or {}).get("incremental_field")
            resulting_incremental_field = (
                data.get("incremental_field") if "incremental_field" in data else stored_incremental_field
            )
            switches_sync_type = resulting_sync_type != instance.sync_type
            turns_sync_on = validated_data.get("should_sync") is True and not instance.should_sync
            had_incremental_field = bool(stored_incremental_field)
            if not resulting_incremental_field and (switches_sync_type or turns_sync_on or had_incremental_field):
                replication = (
                    "incremental" if resulting_sync_type == ExternalDataSchema.SyncType.INCREMENTAL else "append only"
                )
                raise ValidationError(
                    f"'{instance.name}' needs an incremental field for {replication} replication. "
                    "Choose the field that tracks when rows change, or switch it to full table replication."
                )

        trigger_refresh = False
        # Update the validated_data with incremental fields
        if resulting_sync_type in incremental_style_types:
            payload = instance.sync_type_config

            if "primary_key_columns" in data:
                new_pk = data.get("primary_key_columns")
                old_pk = instance.sync_type_config.get("primary_key_columns")
                # Only swapping an established key breaks merge identity against already-synced
                # rows. A keyless incremental table can't merge at all, and picking its first key
                # is the fix we tell the user to apply, so don't block that.
                if (
                    resulting_sync_type == ExternalDataSchema.SyncType.INCREMENTAL
                    and old_pk
                    and new_pk != old_pk
                    and instance.table is not None
                ):
                    raise ValidationError(
                        "Primary key cannot be changed after data has been synced. "
                        "Delete the synced data first, then change the primary key."
                    )
                payload["primary_key_columns"] = new_pk

            # Detect incremental field changes before mutating payload
            incremental_field_changed = False
            incremental_field = data.get("incremental_field")
            if resulting_sync_type in (ExternalDataSchema.SyncType.INCREMENTAL, ExternalDataSchema.SyncType.APPEND):
                if "incremental_field" in data:
                    incremental_field_changed = (
                        payload.get("incremental_field") != incremental_field
                        or payload.get("incremental_field_last_value") is None
                    )

            # Webhook schemas derive their incremental field from the source, so a null here is the
            # client's "not applicable", not an intentional clear. Writing it would wipe the cursor
            # config a previous append/incremental sync built up, turning the webhook initial sync
            # into an unbounded full-history scan with no durable watermark progress.
            is_webhook_target = resulting_sync_type == ExternalDataSchema.SyncType.WEBHOOK
            if "incremental_field" in data and not (is_webhook_target and incremental_field is None):
                payload["incremental_field"] = incremental_field
            if "incremental_field_type" in data and not (
                is_webhook_target and data.get("incremental_field_type") is None
            ):
                payload["incremental_field_type"] = data.get("incremental_field_type")

            # Lookback only applies to incremental — merge-by-PK makes re-reading the overlap window
            # idempotent. `null` clears it.
            if (
                resulting_sync_type == ExternalDataSchema.SyncType.INCREMENTAL
                and "incremental_field_lookback_seconds" in data
            ):
                payload["incremental_field_lookback_seconds"] = data.get("incremental_field_lookback_seconds")

            if resulting_sync_type == ExternalDataSchema.SyncType.INCREMENTAL and "cdc_table_mode" in data:
                trigger_refresh = (
                    _apply_incremental_history_mode(instance, data, payload, history_mode_before) or trigger_refresh
                )
            if (
                resulting_sync_type == ExternalDataSchema.SyncType.INCREMENTAL
                and payload.get(INCREMENTAL_HISTORY_KEY)
                and is_history_table_mode(payload.get("cdc_table_mode"))
            ):
                _refuse_ineligible_incremental_history(payload)

            if incremental_field_changed:
                if instance.table is not None and isinstance(incremental_field, str):
                    max_value = instance.table.get_max_value_for_column(incremental_field)
                    if max_value:
                        instance.update_incremental_field_value(max_value, save=False)
                    else:
                        # if we can't get the max value, reset the table
                        payload["incremental_field_last_value"] = None
                        trigger_refresh = True

            validated_data["sync_type_config"] = payload
        elif sync_type == ExternalDataSchema.SyncType.CDC:
            payload = instance.sync_type_config
            if payload.get("cdc_mode") is None:
                payload["cdc_mode"] = "snapshot"
            cdc_table_mode = data.get("cdc_table_mode")
            if cdc_table_mode in ("consolidated", "cdc_only", "both"):
                payload["cdc_table_mode"] = cdc_table_mode
            elif instance.sync_type != ExternalDataSchema.SyncType.CDC and not instance.keeps_history:
                # The API reports a schema that left CDC as consolidated.
                payload["cdc_table_mode"] = "consolidated"

            # CDC needs a PK for UPDATE/DELETE merges. Accept the caller's PK or reuse what
            # discovery already stored; refuse the switch when neither is set.
            _apply_primary_key_columns(data, payload, instance, "CDC")
            if instance.sync_type != ExternalDataSchema.SyncType.CDC:
                # A table joining CDC starts from a fresh snapshot, even when an earlier sync
                # method or an earlier CDC period already loaded it. The snapshot moves to
                # streaming only when initial_sync_complete goes from False to True, so a table
                # left at True repeats the full snapshot on every scheduled run. A capture
                # position from an earlier CDC period belongs to a dropped slot.
                payload["cdc_mode"] = "snapshot"
                for stale_key in (
                    "cdc_last_log_position",
                    CDC_RESET_PENDING_KEY,
                    CDC_SNAPSHOT_LANE_KEY,
                    CDC_SNAPSHOT_POSITION_KEY,
                ):
                    payload.pop(stale_key, None)
                instance.initial_sync_complete = False
                validated_data["initial_sync_complete"] = False

            validated_data["sync_type_config"] = payload
        elif sync_type == ExternalDataSchema.SyncType.XMIN:
            payload = instance.sync_type_config

            # xmin requires a primary key for clean upsert dedup, mirroring CDC. Accept the caller's
            # PK or reuse what discovery already stored; refuse the switch when neither is set.
            _apply_primary_key_columns(data, payload, instance, "xmin replication")

            validated_data["sync_type_config"] = payload
        else:
            # For CDC schemas where sync_type isn't being changed, still allow cdc_table_mode updates
            if instance.sync_type == ExternalDataSchema.SyncType.CDC and "cdc_table_mode" in data:
                cdc_table_mode = data.get("cdc_table_mode")
                if cdc_table_mode in ("consolidated", "cdc_only", "both"):
                    payload = instance.sync_type_config
                    payload["cdc_table_mode"] = cdc_table_mode
                    validated_data["sync_type_config"] = payload

        # Checked once the branches above settle the mode and the key, because `enabled_columns` alone
        # can also bring a validity column into the history table.
        resulting_config = validated_data.get("sync_type_config", instance.sync_type_config) or {}
        if resulting_sync_type == ExternalDataSchema.SyncType.CDC or (
            resulting_sync_type == ExternalDataSchema.SyncType.INCREMENTAL
            and resulting_config.get(INCREMENTAL_HISTORY_KEY)
        ):
            _refuse_reserved_columns(
                instance,
                previous_mode=previous_cdc_table_mode,
                previous_enabled_columns=previous_enabled_columns,
                previous_primary_keys=original_sync_type_config.get("primary_key_columns"),
                new_mode=resulting_config.get("cdc_table_mode"),
                new_enabled_columns=validated_data.get("enabled_columns", previous_enabled_columns),
                new_primary_keys=resulting_config.get("primary_key_columns"),
                resulting_config=resulting_config,
                kept_history=history_mode_before is not None,
                captures=resulting_sync_type == ExternalDataSchema.SyncType.CDC,
            )
            instance.sync_type_config = resulting_config
            validated_data["sync_type_config"] = resulting_config

        # Its table and the history table would share one name and one storage folder.
        if (
            validated_data.get("should_sync")
            and not instance.should_sync
            and is_another_schemas_history_table(instance)
        ):
            raise ValidationError(
                f"{instance.name} has the same name as the history table of another table of this source, so it "
                "can't sync. Rename the table on your database to sync it."
            )

        history_table_to_drop = (
            self._history_table_to_drop(instance, validated_data, rebuilding=masks_rebuild_history)
            if drop_history
            else None
        )

        should_sync = validated_data.get("should_sync", None)
        sync_time_of_day_in_payload = "sync_time_of_day" in data
        sync_time_of_day = data.get("sync_time_of_day", None)
        was_sync_frequency_updated = False
        was_sync_time_of_day_updated = False
        source = instance.source

        # "1min" is rejected at the field level, but a schema whose stored interval predates the
        # 5-minute floor keeps working until migrated. When such a schema stops being CDC (the only
        # type that ever allowed 1min), clamp the inherited cadence to the floor so the switch
        # doesn't dead-end. The clamp flows through the sync_frequency handling below.
        resulting_sync_type = sync_type if "sync_type" in data else instance.sync_type
        # An explicit `"sync_type": null` is saved too, so only an omitted field keeps the current type.
        is_cdc = resulting_sync_type == ExternalDataSchema.SyncType.CDC
        leaving_cdc = instance.sync_type == ExternalDataSchema.SyncType.CDC and not is_cdc
        resulting_frequency = sync_frequency
        if not resulting_frequency and instance.sync_frequency_interval is not None:
            resulting_frequency = sync_frequency_interval_to_sync_frequency(instance.sync_frequency_interval)
        if (
            resulting_frequency in LEGACY_SUB_FLOOR_SYNC_FREQUENCIES
            and resulting_sync_type != ExternalDataSchema.SyncType.CDC
        ):
            sync_frequency = FLOOR_SYNC_FREQUENCY

        sync_frequency_shortened = False
        if sync_frequency:
            sync_frequency_interval = sync_frequency_to_sync_frequency_interval(sync_frequency)

            if sync_frequency_interval != instance.sync_frequency_interval:
                was_sync_frequency_updated = True
                sync_frequency_shortened = (
                    sync_frequency_interval is not None
                    and instance.sync_frequency_interval is not None
                    and sync_frequency_interval < instance.sync_frequency_interval
                )
                validated_data["sync_frequency_interval"] = sync_frequency_interval
                instance.sync_frequency_interval = sync_frequency_interval

        if sync_time_of_day is not None:
            try:
                new_time = dt.datetime.strptime(str(sync_time_of_day), "%H:%M:%S").time()
            except ValueError:
                raise ValidationError("Invalid sync time of day")

            if new_time != instance.sync_time_of_day:
                was_sync_time_of_day_updated = True
                validated_data["sync_time_of_day"] = sync_time_of_day
                instance.sync_time_of_day = sync_time_of_day
        else:
            if sync_time_of_day_in_payload and sync_time_of_day != instance.sync_time_of_day:
                was_sync_time_of_day_updated = True
                validated_data["sync_time_of_day"] = None
                instance.sync_time_of_day = None

        # The schedule settings resend the interval and time on every save, so only a changed value restarts the clock.
        full_refresh_interval_days = validated_data.get(
            "full_refresh_interval_days", instance.full_refresh_interval_days
        )
        full_refresh_time_of_day = validated_data.get("full_refresh_time_of_day", instance.full_refresh_time_of_day)
        if full_refresh_interval_days is not None and resulting_sync_type not in SCHEDULED_FULL_REFRESH_SYNC_TYPES:
            requested_days = validated_data.get("full_refresh_interval_days")
            if requested_days is not None and requested_days != instance.full_refresh_interval_days:
                raise ValidationError({"full_refresh_interval_days": SCHEDULED_FULL_REFRESH_SYNC_TYPE_ERROR})
            full_refresh_interval_days = None
        if (
            full_refresh_interval_days is not None
            and ("full_refresh_interval_days" in validated_data or was_sync_frequency_updated)
            and instance.sync_frequency_interval is not None
            and dt.timedelta(days=full_refresh_interval_days) < instance.sync_frequency_interval
        ):
            raise ValidationError(
                {
                    "full_refresh_interval_days": SCHEDULED_FULL_REFRESH_TOO_SHORT_ERROR.format(
                        days=instance.sync_frequency_interval.days
                    )
                }
            )
        # A time kept without an interval would apply silently to the next interval a caller sets.
        if full_refresh_interval_days is None:
            full_refresh_time_of_day = None
            if "full_refresh_time_of_day" in validated_data:
                validated_data["full_refresh_time_of_day"] = None
        if (
            full_refresh_interval_days != instance.full_refresh_interval_days
            or full_refresh_time_of_day != instance.full_refresh_time_of_day
        ):
            instance.full_refresh_interval_days = full_refresh_interval_days
            instance.full_refresh_time_of_day = full_refresh_time_of_day
            instance.restart_full_refresh_clock()
            validated_data["full_refresh_interval_days"] = full_refresh_interval_days
            validated_data["full_refresh_time_of_day"] = full_refresh_time_of_day
            validated_data["next_full_refresh_at"] = instance.next_full_refresh_at

        # A row can still carry a null interval from before that rejection. Turning the sync on, or
        # moving its time of day, rebuilds the schedule, which a null interval cannot do. Turning
        # the sync off only pauses the schedule, so it stays allowed.
        if source.supports_scheduled_sync and instance.sync_frequency_interval is None:
            if should_sync is True or was_sync_time_of_day_updated:
                raise ValidationError({"sync_frequency": NO_SYNC_FREQUENCY_ERROR})

        # Checked only when this request sets the frequency or the sync type, so a row that already has a
        # slower frequency still accepts unrelated edits.
        if (
            resulting_sync_type == ExternalDataSchema.SyncType.CDC
            and (was_sync_frequency_updated or "sync_type" in data)
            and instance.sync_frequency_interval is not None
            and instance.sync_frequency_interval > CDC_MAX_SYNC_FREQUENCY_INTERVAL
        ):
            raise ValidationError({"sync_frequency": CDC_SYNC_FREQUENCY_TOO_SLOW_ERROR})

        if source.supports_scheduled_sync and should_sync is True and sync_type is None and instance.sync_type is None:
            raise ValidationError("Sync type must be set up first before enabling schema")

        # Catches a CDC schema being flipped on later when sync_type isn't changing — the
        # sync_type branch above doesn't run, so PK presence isn't enforced there.
        if should_sync is True and not instance.should_sync and is_cdc and not instance.primary_key_columns:
            raise ValidationError(
                f"CDC requires a primary key on table '{instance.name}'. "
                "Add a primary key on the source table and retry."
            )

        # Switching sync type across the xmin boundary changes the physical Delta schema: xmin
        # force-projects a non-nullable `_ph_xmin` control column that no other sync type writes.
        # Reusing the existing Delta table fails the write — the column is missing on the way in, or
        # lingers on the way out — so force a full resync to rebuild the table from scratch.
        crosses_xmin = sync_type != instance.sync_type and ExternalDataSchema.SyncType.XMIN in (
            sync_type,
            instance.sync_type,
        )
        # cdc_only wrote the consolidated table at most once, so a sync type that goes on from that table
        # would skip every change since then.
        leaves_cdc_only = sync_type != instance.sync_type and history_mode_before == "cdc_only"
        if "sync_type" in data and (crosses_xmin or leaves_cdc_only):
            if is_any_external_data_schema_paused(instance.team_id):
                raise ValidationError(
                    "Monthly sync limit reached. Please increase your billing limit before changing "
                    "the sync type — a full re-sync would be required."
                )
            validated_data.setdefault("sync_type_config", instance.sync_type_config)
            validated_data["sync_type_config"]["reset_pipeline"] = True
            if should_sync if should_sync is not None else instance.should_sync:
                trigger_refresh = True

        # When re-enabling a webhook schema, request a pipeline reset so a gap from the
        # off-window gets filled. Poll-backfillable sources honor it as a wipe plus full
        # re-crawl; webhook-only sources (no poll backfill) resume webhook ingestion over
        # the existing table instead of wiping it — see handle_reset_or_full_refresh.
        if (
            should_sync is True
            and instance.should_sync is False
            and instance.is_webhook
            and instance.initial_sync_complete
        ):
            validated_data.setdefault("sync_type_config", instance.sync_type_config)
            validated_data["sync_type_config"]["reset_pipeline"] = True
            trigger_refresh = True

        # Rows already synced hold the old values, and the column changes type between the source
        # type and text, so a mask change rebuilds the table. CDC takes a new snapshot further down.
        # The rebuild is staged on the locked row: a run can clear an earlier reset, or repair can stage
        # one, between this request's read and its save.
        if masked_columns_changed:
            view = self.context.get("view")
            if adds_a_mask and reseeds_history:
                history_for_mask = registered_history_table(instance)
                if history_for_mask is not None and history_for_mask.id != instance.table_id:
                    require_companion_table_editor(request, view, history_for_mask)
            for retained_table in DataWarehouseTable.retained_unlinked_tables_for_schema(instance):
                if retained_table.id != instance.table_id:
                    require_companion_table_editor(request, view, retained_table)

        stage_locked_config: Callable[[dict[str, Any], ExternalDataSchema], None] | None = None
        if masked_columns_changed:
            will_sync = should_sync if should_sync is not None else instance.should_sync
            requested_masked_columns = validated_data.get("masked_columns")

            def _retained_mask_table_ids(locked: ExternalDataSchema) -> list[uuid.UUID]:
                if not adds_a_mask:
                    return []
                ids: list[uuid.UUID] = [
                    table.id for table in DataWarehouseTable.retained_unlinked_tables_for_schema(locked)
                ]
                if reseeds_history:
                    history = registered_history_table(locked)
                    if history is not None:
                        ids.append(history.id)
                return ids

            if not is_cdc:
                validated_data.setdefault("sync_type_config", instance.sync_type_config)

                def _stage_non_cdc(config: dict[str, Any], locked: ExternalDataSchema) -> None:
                    _stage_mask_rebuild(
                        config,
                        previous_masked_columns=locked.masked_columns,
                        new_masked_columns=requested_masked_columns,
                        retained_table_ids=_retained_mask_table_ids(locked),
                    )

                stage_locked_config = _stage_non_cdc
                if will_sync:
                    trigger_refresh = True
            elif will_sync:
                # Staged in this save, so capture still finishes the reset if the hand-over after it fails.
                def _stage_handed_over(config: dict[str, Any], locked: ExternalDataSchema) -> None:
                    _stage_handed_over_mask_reset(
                        config,
                        previous_masked_columns=locked.masked_columns,
                        new_masked_columns=requested_masked_columns,
                        retained_table_ids=_retained_mask_table_ids(locked),
                    )

                stage_locked_config = _stage_handed_over
            else:
                # Capture does not read a table that does not sync, so the new snapshot is staged in this
                # save. A self-managed publication takes no snapshot of its own when the table is turned on.
                def _stage_disabled_cdc(config: dict[str, Any], locked: ExternalDataSchema) -> None:
                    _stage_disabled_cdc_mask_snapshot(
                        config,
                        previous_masked_columns=locked.masked_columns,
                        new_masked_columns=requested_masked_columns,
                        retained_table_ids=_retained_mask_table_ids(locked),
                    )

                stage_locked_config = _stage_disabled_cdc
                instance.initial_sync_complete = False
                validated_data["initial_sync_complete"] = False

        effective_enabled_columns = (
            validated_data["enabled_columns"]
            if "enabled_columns" in validated_data
            else _resolved_saved_enabled_columns(instance)
        )
        previous_incremental_field = original_sync_type_config.get("incremental_field")
        resulting_incremental_field = (instance.sync_type_config or {}).get("incremental_field")
        previous_primary_keys = original_sync_type_config.get("primary_key_columns")
        resulting_primary_keys = (instance.sync_type_config or {}).get("primary_key_columns")
        projection_inputs_changed = enabled_columns_changed or (
            effective_enabled_columns is not None
            and (
                resulting_incremental_field != previous_incremental_field
                or resulting_primary_keys != previous_primary_keys
            )
        )
        if projection_inputs_changed:
            previous_stage_locked = stage_locked_config

            def _stage_with_selection_generation(config: dict[str, Any], locked: ExternalDataSchema) -> None:
                if previous_stage_locked is not None:
                    previous_stage_locked(config, locked)
                _bump_column_selection_generation(config)

            stage_locked_config = _stage_with_selection_generation

        projection_removed_table_ids: set[uuid.UUID] = set()
        if source.is_direct_query:
            direct_engine_adapter = get_direct_query_engine(source.direct_engine)
            # Direct-mode lifecycle hooks that need a fresh DataWarehouseTable projection:
            # (1) row is being re-exposed (should_sync flipping False → True);
            # (2) the column-picker selection changed on an already-exposed row.
            newly_exposed = should_sync is True and instance.should_sync is False
            projection_needs_refresh = enabled_columns_changed and instance.table is not None and instance.should_sync
            if direct_engine_adapter is not None and (newly_exposed or projection_needs_refresh):
                previous_columns = set((instance.table.columns or {}).keys()) if instance.table is not None else set()
                reprojected_table = direct_engine_adapter.reproject_table(
                    instance,
                    source=source,
                    enabled_columns=validated_data.get("enabled_columns", instance.enabled_columns),
                )
                validated_data["table"] = reprojected_table
                if projection_needs_refresh:
                    new_columns = (
                        set((reprojected_table.columns or {}).keys()) if reprojected_table is not None else set()
                    )
                    if previous_columns - new_columns:
                        if instance.table is not None:
                            projection_removed_table_ids.add(instance.table.id)
                        if reprojected_table is not None:
                            projection_removed_table_ids.add(reprojected_table.id)

            if direct_engine_adapter is not None and should_sync is False and instance.should_sync is True:
                direct_engine_adapter.hide_table(instance.table)
        elif projection_inputs_changed:
            # Warehouse mode: hide newly-disabled columns from HogQL immediately. Restoration
            # (reset to None or re-enabling a column) is deferred to the next sync — Delta may
            # not contain the column yet, so exposing it now would surface all-NULL queries.
            tables_by_id: dict[uuid.UUID, DataWarehouseTable] = {}
            if instance.table is not None:
                tables_by_id[instance.table.id] = instance.table
            # Companion history tables and unlinked former consolidated tables stay queryable alongside
            # or after mode switches, so unselected columns are pruned and invalidated there too.
            history_table = registered_history_table(instance)
            if history_table is not None:
                tables_by_id.setdefault(history_table.id, history_table)
            for retained_table in DataWarehouseTable.retained_unlinked_tables_for_schema(instance):
                tables_by_id.setdefault(retained_table.id, retained_table)
            # Check editor access on every companion/retained table before mutating any table's columns.
            view = self.context.get("view")
            for table in tables_by_id.values():
                if table.id != instance.table_id:
                    require_companion_table_editor(request, view, table)
            raw_source_map = (instance.sync_type_config or {}).get("column_source_names")
            column_source_names = (
                {k: v for k, v in raw_source_map.items() if isinstance(k, str) and isinstance(v, str)}
                if isinstance(raw_source_map, dict)
                else None
            )
            raw_ambiguous = (instance.sync_type_config or {}).get("ambiguous_storage_columns")
            ambiguous_storage_columns = (
                [col for col in raw_ambiguous if isinstance(col, str)] if isinstance(raw_ambiguous, list) else None
            )
            raw_by_table = (instance.sync_type_config or {}).get("column_source_names_by_table_id")
            raw_ambig_by_table = (instance.sync_type_config or {}).get("ambiguous_storage_columns_by_table_id")
            schema_metadata = instance.schema_metadata if isinstance(instance.schema_metadata, dict) else None
            for table in tables_by_id.values():
                current_columns = table.columns or {}
                table_key = str(table.id)
                raw_table_source_map = raw_by_table.get(table_key) if isinstance(raw_by_table, dict) else None
                has_table_map = isinstance(raw_table_source_map, dict)
                effective_source_map = (
                    {k: v for k, v in raw_table_source_map.items() if isinstance(k, str) and isinstance(v, str)}
                    if isinstance(raw_table_source_map, dict)
                    else column_source_names
                )
                if isinstance(raw_ambig_by_table, dict) and table_key in raw_ambig_by_table:
                    raw_table_ambiguous = raw_ambig_by_table.get(table_key)
                    effective_ambiguous = (
                        [col for col in raw_table_ambiguous if isinstance(col, str)]
                        if isinstance(raw_table_ambiguous, list)
                        else None
                    )
                elif has_table_map:
                    effective_ambiguous = None
                else:
                    effective_ambiguous = ambiguous_storage_columns
                known_source_columns = (
                    canonical_source_column_names(schema_metadata, effective_source_map, effective_ambiguous) or None
                )
                # A history table also carries its validity and partition columns, which no source column selects.
                # Use strict projection (fall_back_to_all_columns=False) so replacing the only synced column with
                # an unsynced column still prunes metadata, drops stale stats, and invalidates downstream models.
                if table.is_history_table:
                    projected_columns = registered_history_columns(
                        current_columns,
                        effective_enabled_columns,
                        instance.primary_key_columns,
                        instance.incremental_field,
                        ph_naming=table.has_ph_history_naming,
                        fall_back_to_all_columns=False,
                        known_source_columns=known_source_columns,
                        column_source_names=effective_source_map,
                        ambiguous_storage_columns=effective_ambiguous,
                    )
                else:
                    projected_columns = _filter_dwh_columns_by_enabled_columns(
                        current_columns,
                        effective_enabled_columns,
                        instance.primary_key_columns,
                        instance.incremental_field,
                        fall_back_to_all_columns=False,
                        known_source_columns=known_source_columns,
                        column_source_names=effective_source_map,
                        ambiguous_storage_columns=effective_ambiguous,
                    )
                if projected_columns != current_columns:
                    removed_columns = set(current_columns) - set(projected_columns)
                    table.columns = projected_columns
                    table.save(update_fields=["columns"])
                    delete_stale_column_statistics(
                        instance.team_id,
                        table.id,
                        projected_columns.keys(),
                        removed_columns=removed_columns,
                    )
                    projection_removed_table_ids.add(table.id)

        if projection_removed_table_ids:
            validated_data.setdefault("sync_type_config", instance.sync_type_config)[
                "materialization_invalidated_at"
            ] = dt.datetime.now(dt.UTC).isoformat()

        # CDC publication management: add/remove table when toggling should_sync
        # A reset handed to capture paused the schedule, and capture only finishes a reset for a CDC table,
        # so a table leaving CDC drops the pending reset and resumes its schedule itself.
        resume_paused_schedule = leaving_cdc and bool((instance.sync_type_config or {}).get(CDC_RESET_PENDING_KEY))
        if resume_paused_schedule:
            instance.sync_type_config.pop(CDC_RESET_PENDING_KEY, None)
        # Capture stops buffering the table, whoever manages the publication, so a later return to CDC
        # must empty the buffer before its new snapshot.
        if leaving_cdc:
            instance.sync_type_config.pop(CDC_SNAPSHOT_LANE_KEY, None)
            instance.sync_type_config.pop(CDC_SNAPSHOT_POSITION_KEY, None)
        # A schema that comes back to incremental chooses history again, with the checks and the reload.
        if resulting_sync_type != ExternalDataSchema.SyncType.INCREMENTAL and instance.sync_type_config:
            instance.sync_type_config.pop(INCREMENTAL_HISTORY_KEY, None)
        publication_removal: Callable[[], None] | None = None
        if (is_cdc or leaving_cdc) and source_type_supports_cdc(source.source_type):
            publication_removal = self._handle_cdc_publication_change(
                instance, source, should_sync, sync_type, leaving_cdc, validated_data
            )

        if trigger_refresh:
            instance.sync_type_config.update({"reset_pipeline": True})
            validated_data["sync_type_config"].update({"reset_pipeline": True})

        resulting_keeps_history = ExternalDataSchema(
            sync_type=validated_data.get("sync_type", instance.sync_type), sync_type_config=instance.sync_type_config
        ).keeps_history
        if copy_access_rules_to_history and request is not None:
            stage_access_rules_copy(instance, cast(User, request.user), keeps_history=resulting_keeps_history)
        elif not resulting_keeps_history or history_mode_before is None:
            # An editor who keeps history on can't withdraw an admin's request; turning history off or turning it
            # on again without the copy does.
            stage_access_rules_copy(instance, None, keeps_history=resulting_keeps_history)

        # Dropping a history table soft-deletes its DataWarehouseJoin links, so resolve models that
        # depend on it (including join-only models) before the drop removes those links, and persist
        # a per-model cutoff so in-flight runs cannot publish or relink stale unmasked rows afterward.
        pre_resolved_history_model_ids: set[uuid.UUID] = set()
        if history_table_to_drop is not None and (
            masked_columns_changed or history_table_to_drop.id in projection_removed_table_ids
        ):
            pre_resolved_history_model_ids = data_modeling_api.downstream_saved_queries_for_warehouse_table(
                instance.team_id, history_table_to_drop.id
            )
            if pre_resolved_history_model_ids:
                prior_stage_locked = stage_locked_config

                def _stage_with_history_model_cutoffs(config: dict[str, Any], locked: ExternalDataSchema) -> None:
                    if prior_stage_locked is not None:
                        prior_stage_locked(config, locked)
                    cutoff_iso = dt.datetime.now(dt.UTC).isoformat()
                    raw_cutoffs = config.get("invalidated_saved_query_cutoffs")
                    cutoffs: dict[str, str] = (
                        {k: v for k, v in raw_cutoffs.items() if isinstance(k, str) and isinstance(v, str)}
                        if isinstance(raw_cutoffs, dict)
                        else {}
                    )
                    for model_id in pre_resolved_history_model_ids:
                        cutoffs[str(model_id)] = cutoff_iso
                    config["invalidated_saved_query_cutoffs"] = cutoffs

                stage_locked_config = _stage_with_history_model_cutoffs

        if history_table_to_drop is not None and masks_rebuild_history:
            self._empty_history_table_for_mask(instance, keep_record=resulting_keeps_history)
        elif adds_a_mask:
            self._purge_history_staging_for_mask(instance)

        if should_sync is False:
            # The customer chose to keep the schema off, so it no longer counts as stopped by PostHog.
            # Staff tools re-enable only stopped schemas, and the failure digest reports only those.
            # Cleared whatever this request loaded, because a stop can commit after the load.
            validated_data["auto_disabled_at"] = None

        source_floor_may_change = was_sync_frequency_updated or (
            should_sync is not None and should_sync != instance.should_sync
        )
        batch_view_cadences: list[ViewCadenceSnapshot] | None = self.context.get(VIEW_CADENCE_SNAPSHOTS_CONTEXT_KEY)
        view_cadences_before = (
            data_modeling_api.snapshot_view_cadences_for_table(
                instance.team_id,
                instance.table_id,
                skip_dag_ids=[dag_id for snapshot in batch_view_cadences or [] for dag_id in snapshot.cadences_by_dag],
            )
            if source_floor_may_change
            else None
        )

        # Persist the schema update, mask bound cleanup, and downstream model unlinks in one
        # transaction so no concurrent HogQL read can observe the post-mask cache revision while
        # a downstream model still points at a stale plaintext backing table.
        with transaction.atomic():
            updated_instance = self._save_merging_sync_type_config(
                instance, validated_data, original_sync_type_config, stage_locked_config
            )
            tables_to_invalidate_materializations: set[uuid.UUID] = set(projection_removed_table_ids)
            if masked_columns_changed:
                # Profiles computed before the mask hold plaintext bounds, and the profiler recomputes them only daily.
                history_table = registered_history_table(updated_instance) or history_table_to_drop
                raw_source_map = (updated_instance.sync_type_config or {}).get("column_source_names")
                mask_column_source_names = (
                    {k: v for k, v in raw_source_map.items() if isinstance(k, str) and isinstance(v, str)}
                    if isinstance(raw_source_map, dict)
                    else None
                )
                raw_meta_cols = (updated_instance.schema_metadata or {}).get("columns")
                mask_known_source_columns = (
                    [col["name"] for col in raw_meta_cols if isinstance(col, dict) and isinstance(col.get("name"), str)]
                    if isinstance(raw_meta_cols, list)
                    else None
                )
                mask_tables_by_id: dict[uuid.UUID, DataWarehouseTable] = {}
                if updated_instance.table is not None:
                    mask_tables_by_id[updated_instance.table.id] = updated_instance.table
                if history_table is not None:
                    mask_tables_by_id.setdefault(history_table.id, history_table)
                for retained_table in DataWarehouseTable.retained_unlinked_tables_for_schema(updated_instance):
                    mask_tables_by_id.setdefault(retained_table.id, retained_table)
                raw_mask_by_table = (updated_instance.sync_type_config or {}).get("column_source_names_by_table_id")
                for table_id in {updated_instance.table_id, *mask_tables_by_id.keys()}:
                    raw_table_map = (
                        raw_mask_by_table.get(str(table_id))
                        if table_id is not None and isinstance(raw_mask_by_table, dict)
                        else None
                    )
                    table_mask_source_map = (
                        {k: v for k, v in raw_table_map.items() if isinstance(k, str) and isinstance(v, str)}
                        if isinstance(raw_table_map, dict)
                        else mask_column_source_names
                    )
                    clear_masked_column_bounds(
                        updated_instance.team_id,
                        table_id,
                        updated_instance.masked_columns,
                        column_source_names=table_mask_source_map,
                        known_source_columns=mask_known_source_columns,
                    )
                    if table_id is not None:
                        tables_to_invalidate_materializations.add(table_id)
            for table_id in tables_to_invalidate_materializations:
                data_modeling_api.invalidate_materializations_for_warehouse_table(updated_instance.team_id, table_id)
            if pre_resolved_history_model_ids:
                data_modeling_api.invalidate_materializations_for_saved_queries(
                    updated_instance.team_id, pre_resolved_history_model_ids
                )
            if masked_columns_changed or projection_inputs_changed:
                from products.warehouse_sources.backend.facade.api import invalidate_team_warehouse_projection_revision

                transaction.on_commit(
                    functools.partial(invalidate_team_warehouse_projection_revision, updated_instance.team_id)
                )
        if masked_columns_changed or projection_inputs_changed:
            from products.warehouse_sources.backend.facade.api import invalidate_team_warehouse_projection_revision

            invalidate_team_warehouse_projection_revision(updated_instance.team_id)
        if publication_removal is not None:
            self._run_temporal_side_effect(publication_removal)
        # Ahead of the side effects below, because a sync they start would block the drop.
        if history_table_to_drop is not None and not masks_rebuild_history:
            self._run_temporal_side_effect(lambda: self._drop_history_table_after_mode_change(updated_instance))

        # A version repin invalidates any in-flight import: retried/resumed activities re-resolve
        # the version from the DB, so letting the run finish would mix two vendor API versions in
        # one table. Cancel it; the user decides when to sync again.
        # A mask change cancels it too, as the resync button does, so the masking rebuild starts now
        # instead of waiting for the next schedule tick.
        import_cancelled = False
        if api_version_changed or (masked_columns_changed and not is_cdc):
            running_job = (
                ExternalDataJob.objects.filter(schema_id=instance.pk, team_id=instance.team_id)
                .order_by("-created_at")
                .first()
            )
            if running_job and running_job.workflow_id and running_job.status == "Running":

                def cancel_running_import() -> None:
                    try:
                        cancel_external_data_workflow(running_job.workflow_id)
                    except temporalio.service.RPCError as e:
                        logger.exception(
                            "Could not cancel running workflow after a schema change",
                            schema_id=str(instance.id),
                            workflow_id=running_job.workflow_id,
                            reason="api_version_change" if api_version_changed else "mask_change",
                            exc_info=e,
                        )

                self._run_temporal_side_effect(cancel_running_import)
                import_cancelled = True

        # A refresh, a mask rebuild, a CDC re-snapshot or an API version change in the same request already
        # decides when the table syncs next, so a shorter cadence does not start a second sync.
        sync_now_for_shorter_cadence = sync_frequency_shortened and not (
            trigger_refresh
            or masked_columns_changed
            or api_version_changed
            or (
                is_cdc
                and "cdc_table_mode" in data
                and _cdc_table_mode_change_needs_resnapshot(previous_cdc_table_mode, data.get("cdc_table_mode"))
            )
        )

        if source.supports_scheduled_sync and (
            should_sync is not None
            or was_sync_frequency_updated
            or was_sync_time_of_day_updated
            or resume_paused_schedule
        ):

            def update_schedule() -> None:
                should_sync_value = should_sync if should_sync is not None else updated_instance.should_sync
                # A reset left to capture keeps the schedule paused, and capture unpauses it once the reset is done.
                reset_pending = bool((updated_instance.sync_type_config or {}).get(CDC_RESET_PENDING_KEY))
                # Repair CDC unpauses the tables of a broken source, so an edit must not. A repair that
                # is already running has listed its tables, so a table turned on now gets no hold. The
                # lock is read first: a repair clears the markers before it releases the lock, so
                # markers read after a free lock belong to no repair that is about to end.
                repair_running = updated_instance.is_cdc and repair_is_running(source)
                source_is_broken = updated_instance.is_cdc and tables_wait_for_repair(source)
                waits_for_repair = source_is_broken and not repair_running
                held = reset_pending or waits_for_repair
                schedule_exists = external_data_workflow_exists(str(updated_instance.id))

                if schedule_exists:
                    if should_sync is False:
                        pause_external_data_schedule(str(updated_instance.id))
                    elif (should_sync is True or (resume_paused_schedule and should_sync_value)) and not held:
                        unpause_external_data_schedule(str(updated_instance.id))
                elif should_sync_value and waits_for_repair:
                    # Repair CDC unpauses a schedule but cannot create one, and a new schedule's
                    # first run would start even while it is paused.
                    sync_external_data_job_workflow(
                        updated_instance, create=True, should_sync=False, trigger_immediately=False
                    )
                    # A repair that started after the checks above may have resumed its tables
                    # before this schedule existed, and it does not come back for it.
                    if not reset_pending and (repair_is_running(source) or not tables_wait_for_repair(source)):
                        unpause_external_data_schedule(str(updated_instance.id))
                elif should_sync_value:
                    # No schedule yet but the schema should be syncing — create (or recover) it. The
                    # schedule is built from the current frequency, so a cadence-only edit on an
                    # enabled-but-unscheduled schema still takes effect.
                    sync_external_data_job_workflow(
                        updated_instance, create=True, should_sync=should_sync_value and not reset_pending
                    )

                # Re-issue an existing schedule when the cadence changed. A disabled schema with no
                # schedule has nothing to update — updating a missing schedule raises "workflow not
                # found" — so its new cadence is just saved and applies if/when it is enabled.
                if (was_sync_frequency_updated or was_sync_time_of_day_updated) and schedule_exists:
                    if source_is_broken:
                        # The pause stays as it is, because a repair may have resumed the table
                        # since the check above, and one that fails must not find it running.
                        sync_external_data_job_workflow(
                            updated_instance, create=False, should_sync=should_sync_value, keep_paused=True
                        )
                    else:
                        sync_external_data_job_workflow(
                            updated_instance, create=False, should_sync=should_sync_value and not reset_pending
                        )
                        # The re-issued schedule first fires at the next slot of the new cadence, so without
                        # a trigger a user who shortens the cadence waits up to a full new interval.
                        if sync_now_for_shorter_cadence and should_sync_value and not reset_pending:
                            _sync_now_for_shorter_cadence(updated_instance)

            self._run_temporal_side_effect(update_schedule)

        if view_cadences_before is not None and batch_view_cadences is not None:
            batch_view_cadences.append(view_cadences_before)
        elif view_cadences_before is not None:
            data_modeling_api.reschedule_views_if_cadence_changed(updated_instance.team_id, [view_cadences_before])

        if trigger_refresh:
            request_manual_runs([updated_instance.id], updated_instance.team_id)
            self._run_temporal_side_effect(
                lambda: trigger_external_data_workflow(updated_instance, buffer_one=import_cancelled)
            )

        if sync_type == ExternalDataSchema.SyncType.WEBHOOK:
            self._maybe_create_webhook(updated_instance)
        elif should_sync is True and updated_instance.sync_type == ExternalDataSchema.SyncType.WEBHOOK:
            self._route_enabled_webhook_table(updated_instance)

        # Sync CDC extraction schedule after any CDC schema change
        if is_cdc or leaving_cdc:

            def sync_cdc_schedule() -> None:
                try:
                    sync_cdc_extraction_schedule(source)
                except Exception as e:
                    logger.exception("Failed to sync CDC extraction schedule", exc_info=e)

            self._run_temporal_side_effect(sync_cdc_schedule)

        # Capture finishes this reset before it reads the change stream again, and it empties the change
        # buffer first: files captured before the change hold the old values and the old column type.
        cdc_mask_reset = is_cdc and masked_columns_changed and updated_instance.should_sync
        if cdc_mask_reset:
            # The save above staged the reset, so the hand-over only pauses the schedule and starts capture.
            self._run_temporal_side_effect(lambda: hand_reset_to_capture(updated_instance, logger, stage=False))

        # If the cdc_table_mode change added a new physical write target, kick a full re-snapshot so the
        # new table is seeded from the current source state. `_seed_cdc_companion_from_snapshot` runs
        # automatically once the snapshot completes via `run_post_load_operations`.
        if is_cdc and "cdc_table_mode" in data and not cdc_mask_reset:
            new_cdc_table_mode = data.get("cdc_table_mode")
            if _cdc_table_mode_change_needs_resnapshot(previous_cdc_table_mode, new_cdc_table_mode):
                logger.info(
                    "cdc_table_mode_changed_resnapshot_triggered",
                    schema_id=str(updated_instance.id),
                    old_cdc_table_mode=previous_cdc_table_mode,
                    new_cdc_table_mode=new_cdc_table_mode,
                )
                self._run_temporal_side_effect(lambda: _reset_cdc_for_full_resnapshot(updated_instance))

        if request is not None:
            report_history_change(
                request.user, updated_instance, history_mode_before=history_mode_before, request=request
            )
        if copy_access_rules_to_history and request is not None:
            # A history table that is already registered gets the rules now; otherwise its registration does.
            try:
                request_access_rules_copy(updated_instance, cast(User, request.user))
            except InvalidObjectAccessControlError as e:
                raise ValidationError({"copy_access_rules_to_history": str(e)})

        return updated_instance

    def _history_table_to_drop(
        self, instance: ExternalDataSchema, validated_data: dict[str, Any], *, rebuilding: bool = False
    ) -> DataWarehouseTable | None:
        """The history table a request with `drop_history_table` deletes, or None when the schema has none."""
        table = registered_history_table(instance)
        if table is None:
            return None
        require_history_table_editor(self.context.get("request"), self.context.get("view"), table)
        resulting_keeps_history = ExternalDataSchema(
            sync_type=validated_data.get("sync_type", instance.sync_type),
            sync_type_config=validated_data.get("sync_type_config", instance.sync_type_config) or {},
        ).keeps_history
        try:
            assert_history_table_droppable(instance, keeps_history=not rebuilding and resulting_keeps_history)
        except HistoryTableDropRefusedError as e:
            raise ValidationError({"drop_history_table": str(e)})
        return table

    def _empty_history_table_for_mask(self, instance: ExternalDataSchema, *, keep_record: bool) -> None:
        """Delete before the mask saves, so a refused delete fails the save. Only a schema that keeps history keeps the
        record, for the rebuild to refill with its access rules."""
        fresh = ExternalDataSchema.objects.get(id=instance.id, team_id=instance.team_id)
        config_before = dict(fresh.sync_type_config or {})
        try:
            dropped = drop_history_table(fresh, rebuilding=True, keep_record=keep_record)
        except HistoryTableDropRefusedError as e:
            raise ValidationError({"drop_history_table": str(e)})
        except Exception as e:
            capture_exception(e)
            raise ValidationError(
                {
                    "drop_history_table": "Couldn't delete the history table's contents, so the mask wasn't saved. Try again."
                }
            )
        if not keep_record and dropped is not None:
            for key in config_before.keys() - (fresh.sync_type_config or {}).keys():
                (instance.sync_type_config or {}).pop(key, None)
            if instance.table_id == dropped.id:
                instance.table = None
        request = self.context.get("request")
        if request is not None:
            report_history_table_deleted(request.user, instance, trigger="mask", request=request)

    def _purge_history_staging_for_mask(self, instance: ExternalDataSchema) -> None:
        """Delete staged history rows, also before a first sync registered the history table."""
        try:
            purge_history_staging(instance)
        except HistoryTableDropRefusedError as e:
            raise ValidationError({"masked_columns": str(e)})
        except Exception as e:
            capture_exception(e)
            raise ValidationError(
                {
                    "masked_columns": "Couldn't delete the rows staged for the history table, so the mask wasn't saved. Try again."
                }
            )

    def _drop_history_table_after_mode_change(self, schema: ExternalDataSchema) -> None:
        try:
            dropped = drop_history_table(schema)
        except HistoryTableDropRefusedError:
            # A sync started after the check above. The table stays, and the later delete can remove it.
            logger.warning("history_table_drop_refused_after_mode_change", schema_id=str(schema.id), exc_info=True)
            return
        except Exception as e:
            capture_exception(e)
            return
        request = self.context.get("request")
        if dropped is not None and request is not None:
            report_history_table_deleted(request.user, schema, trigger="mode_change", request=request)

    def _effective_probe_api_version(self, schema: ExternalDataSchema, source_impl: AnySource) -> str | None:
        """Version the schema will sync with after this request saves.

        An `api_version` in the incoming payload wins over the stored override — a PATCH can change
        version and sync_type together, and gating capabilities under the old version would approve
        a sync method the new version doesn't support. Unvalidated payload values fall through to
        the stored chain (the request 400s in validate() anyway, and the probe must never send an
        unvetted label to the vendor)."""
        data = self.initial_data if isinstance(self.initial_data, dict) else {}
        incoming = data.get("api_version")
        if "api_version" in data and (incoming is None or incoming in source_impl.supported_versions):
            return incoming or schema.source.api_version
        return schema.api_version or schema.source.api_version

    def _probe_webhook_only_schema(self, schema: ExternalDataSchema) -> bool | None:
        source = schema.source
        try:
            source_type = known_source_key(source.source_type)
            source_impl = SourceRegistry.get_source(source_type)
        except Exception:
            return None
        # Only a webhook source reports webhook-only tables, so other sources skip the discovery call.
        if not isinstance(source_impl, WebhookSource):
            return False
        api_version = source_impl.resolve_api_version(self._effective_probe_api_version(schema, source_impl))
        if source_impl.lists_tables_without_credentials:
            try:
                source_schemas = source_impl.get_schemas(
                    source_impl._placeholder_config(),
                    team_id=schema.team_id,
                    names=[schema.name],
                    api_version=api_version,
                )
                return any(s.name == schema.name and s.webhook_only for s in source_schemas)
            except Exception:
                pass
        try:
            source_inputs = SourceInputsStore.load(source)
        except UnreadableSourceInputsError:
            return None
        if not source_inputs:
            return None
        try:
            config = source_impl.parse_config(source_inputs)
            source_schemas = discover_existing_schema(
                get_executor(schema.team_id),
                source_type,
                config,
                schema,
                api_version=api_version,
            )
        except Exception:
            return None
        matched = [s for s in source_schemas if s.name == schema.name]
        if not matched:
            return None
        return any(s.webhook_only for s in matched)

    def _is_webhook_only_schema(self, schema: ExternalDataSchema) -> bool:
        return self._probe_webhook_only_schema(schema) is True

    def xmin_check_applies(self) -> bool:
        # A table already on xmin passed this check when it switched, and the frontend re-sends the
        # current sync_type on every save, so only a switch to xmin runs discovery.
        data = self.initial_data if isinstance(self.initial_data, dict) else {}
        return (
            data.get("sync_type") == ExternalDataSchema.SyncType.XMIN
            and self.instance is not None
            and self.instance.sync_type != ExternalDataSchema.SyncType.XMIN
        )

    def xmin_probe_api_version(self, schema: ExternalDataSchema) -> str | None:
        source_impl = SourceRegistry.get_source(known_source_key(schema.source.source_type))
        return source_impl.resolve_api_version(self._effective_probe_api_version(schema, source_impl))

    def seed_xmin_check(self, xmin_error: str | None) -> None:
        """Pre-fill the xmin result when the caller already checked the table in a batch, so
        update() doesn't run discovery again inside its transaction."""
        self.__dict__["_xmin_unavailable_error_result"] = xmin_error

    def _xmin_unavailable_error_cached(self, schema: ExternalDataSchema) -> str | None:
        if "_xmin_unavailable_error_result" not in self.__dict__:
            errors = xmin_unavailable_errors(schema.source, [schema], self.xmin_probe_api_version(schema))
            self.__dict__["_xmin_unavailable_error_result"] = errors[str(schema.id)]
        return self.__dict__["_xmin_unavailable_error_result"]

    def _webhook_support_error(self, schema: ExternalDataSchema) -> str | None:
        """Why this table can't move to webhook sync, or None when the source advertises webhook
        support for it. Runs discovery so a raw PATCH can't move a table that no webhook event feeds
        into webhook sync."""
        unsupported = f"{schema.name} doesn't support webhook sync. Pick another sync method."
        source = schema.source
        try:
            source_inputs = SourceInputsStore.load(source)
        except UnreadableSourceInputsError:
            return f"Couldn't check whether {schema.name} supports webhook sync. {UNREADABLE_SOURCE_CONFIG_ERROR}"
        if not source_inputs:
            return unsupported
        try:
            source_type = known_source_key(source.source_type)
            source_impl = SourceRegistry.get_source(source_type)
        except Exception:
            return unsupported
        if not isinstance(source_impl, WebhookSource):
            return unsupported
        try:
            config = source_impl.parse_config(source_inputs)
            source_schemas = discover_existing_schema(
                get_executor(schema.team_id),
                source_type,
                config,
                schema,
                api_version=source_impl.resolve_api_version(self._effective_probe_api_version(schema, source_impl)),
            )
        except Exception as e:
            message, is_expected_source_error = source_helpers._classify_refresh_schemas_error(source_impl, e)
            if not is_expected_source_error:
                capture_exception(e, {"source_type": source.source_type, "schema_id": str(schema.id)})
            return f"Couldn't check whether {schema.name} supports webhook sync. {message} Try again."
        if any(s.name == schema.name and s.supports_webhooks for s in source_schemas):
            return None
        return unsupported

    def warm_webhook_only_check(self, instance: ExternalDataSchema) -> None:
        """Pre-run the webhook and xmin validations that reach the external source, caching the results.

        `_is_webhook_only_schema`, `_webhook_support_error` and the xmin check call the source's `get_schemas`,
        which is a network round-trip (e.g. Google Ads OAuth refresh + field query). update() runs these
        same checks, but bulk_update_schemas wraps each update() in a transaction — making the call there
        held the DB connection idle-in-transaction long enough for the server to close it ("the
        connection is closed"). Calling this first (outside the transaction) does the network work up
        front; update() then reads the cached results and still raises per-schema, so failures stay
        isolated to one schema.
        """
        if self._webhook_only_check_applies():
            self._is_webhook_only_schema_cached(instance)
        if self._webhook_support_check_applies():
            self._webhook_support_error_cached(instance)
        if self.xmin_check_applies() and SourceRegistry.get_source(instance.source.source_type).supports_xmin:
            self._xmin_unavailable_error_cached(instance)

    def seed_webhook_only_check(self, webhook_only: bool) -> None:
        """Pre-fill the webhook-only cache when the caller already discovered this table (e.g.
        bulk sync-defaults filling), so warm_webhook_only_check doesn't re-probe the source."""
        self.__dict__["_webhook_only_probe_result"] = webhook_only
        self.__dict__["_webhook_only_result"] = webhook_only

    def _webhook_only_check_applies(self) -> bool:
        # Single source of truth for when the webhook-only check runs, so update() and the
        # pre-transaction warm step can't drift apart and push the network call back into the
        # transaction. Reads `initial_data` (the raw request payload), like update() does.
        data = self.initial_data if isinstance(self.initial_data, dict) else {}
        if "sync_type" in data and data.get("sync_type") != ExternalDataSchema.SyncType.WEBHOOK:
            return True
        if "masked_columns" in data:
            incoming = data.get("masked_columns") or []
            current = (self.instance.masked_columns or []) if self.instance is not None else []
            return incoming != current
        return False

    def _probe_webhook_only_schema_cached(self, schema: ExternalDataSchema) -> bool | None:
        if "_webhook_only_probe_result" not in self.__dict__:
            self.__dict__["_webhook_only_probe_result"] = self._probe_webhook_only_schema(schema)
        return self.__dict__["_webhook_only_probe_result"]

    def _is_webhook_only_schema_cached(self, schema: ExternalDataSchema) -> bool:
        if "_webhook_only_result" not in self.__dict__:
            self.__dict__["_webhook_only_result"] = self._probe_webhook_only_schema_cached(schema) is True
        return self.__dict__["_webhook_only_result"]

    def _webhook_support_check_applies(self) -> bool:
        # The frontend re-sends the current sync_type on every save. Checking only a change keeps an
        # unrelated edit (e.g. pausing the table) working when the lookup fails on expired credentials.
        data = self.initial_data if isinstance(self.initial_data, dict) else {}
        return (
            data.get("sync_type") == ExternalDataSchema.SyncType.WEBHOOK
            and self.instance is not None
            and self.instance.sync_type != ExternalDataSchema.SyncType.WEBHOOK
        )

    def _webhook_support_error_cached(self, schema: ExternalDataSchema) -> str | None:
        if "_webhook_support_error_result" not in self.__dict__:
            self.__dict__["_webhook_support_error_result"] = self._webhook_support_error(schema)
        return self.__dict__["_webhook_support_error_result"]

    def _route_enabled_webhook_table(self, schema: ExternalDataSchema) -> None:
        """Add the route of a table that already syncs by webhook to its source's webhook.

        Enabling such a table sends only `should_sync`, and without its route the webhook drops the table's
        events. Without a webhook the table reports `not_registered`, and enabling it must not register one.
        """
        source = schema.source
        try:
            source_impl = SourceRegistry.get_source(known_source_key(source.source_type))
        except ValueError:
            return
        if not isinstance(source_impl, WebhookSource):
            return
        hog_function_id = route_table_on_enabled_webhook(
            schema.team_id, schema.source_id, source_impl.webhook_mapping_key(schema.name), schema.id
        )
        if hog_function_id is None:
            return

        # A bulk request shares one map, so the first reconciliation of a source covers every table the
        # request enabled there and the rest find nothing left to do.
        pending: dict[uuid.UUID, list[str]] | None = self.context.get(WEBHOOK_EVENT_RECONCILES_CONTEXT_KEY)
        if pending is not None:
            pending.setdefault(schema.source_id, []).append(schema.name)

        def reconcile() -> None:
            if pending is not None and pending.pop(schema.source_id, None) is None:
                return
            names = _enabled_webhook_table_names(schema)
            if not names:
                return
            # Non-fatal: the route is already saved, and data flows once the provider sends the events.
            try:
                config = source_impl.parse_config(SourceInputsStore.load(source))
                result = source_impl.sync_webhook_events(
                    config,
                    get_webhook_url(hog_function_id),
                    schema.team_id,
                    names,
                    api_version=source_impl.resolve_api_version(source.api_version),
                )
                if not result.success:
                    logger.warning("Failed to reconcile webhook events on schema enable", error=result.error)
            except Exception as e:
                logger.warning("Error reconciling webhook events on schema enable", error=str(e))

        self._run_temporal_side_effect(reconcile)

    def _maybe_create_webhook(self, schema: ExternalDataSchema) -> None:
        source = schema.source
        source_inputs = SourceInputsStore.load(source)
        if not source_inputs:
            return

        try:
            source_type = known_source_key(source.source_type)
            source_impl = SourceRegistry.get_source(source_type)
        except Exception as e:
            capture_exception(e)
            return

        if not isinstance(source_impl, WebhookSource):
            return

        try:
            config = source_impl.parse_config(source_inputs)
        except (UndecryptedConfigError, ConfigValueError) as e:
            raise ValidationError(UNREADABLE_SOURCE_CONFIG_ERROR) from e
        # Source pin only: webhook-sync schemas cannot carry a schema-level override (validate()
        # rejects it), so there is no per-schema precedence to honor here.
        effective_api_version = source_impl.resolve_api_version(source.api_version)
        source_schemas = get_executor(schema.team_id).discover_schemas(
            source_type, config, schema.team_id, api_version=effective_api_version
        )
        webhook_source_schemas = {s.name for s in source_schemas if s.supports_webhooks}

        if schema.name not in webhook_source_schemas:
            return

        try:
            hog_fn_result = get_or_create_webhook_hog_function(
                team=schema.team,
                source=source_impl,
                source_id=str(source.pk),
                eligible_schemas=[schema],
                config=config,
            )

            if hog_fn_result.error or hog_fn_result.hog_function_id is None:
                raise ValidationError(
                    f"Failed to set up webhook: {hog_fn_result.error or 'Unknown error'}. "
                    "You can set up the webhook manually from the Webhook tab."
                )

            if hog_fn_result.hog_function_created:
                # Only register the webhook if we're creating the hog function when it didn't exist previously
                result = create_and_register_webhook(
                    source_impl, config, hog_fn_result, schema.team_id, api_version=effective_api_version
                )
                if not result.success:
                    raise ValidationError(
                        f"Failed to register webhook on your source: {result.error or 'Unknown error'}. "
                        "You can set up the webhook manually from the Webhook tab."
                    )
            else:
                # Deferred to keep the provider call out of the surrounding transaction.
                # Fully non-fatal: the table is already enabled by the time this runs, so any
                # failure (bad creds, provider 403, network) must never propagate — it would
                # otherwise 500 the post-commit hook on the bulk path, or roll back the enable
                # on the single-update path. Data still flows once the user fixes provider events.
                def reconcile() -> None:
                    try:
                        reconcile_result = reconcile_webhook_events(
                            source_impl,
                            config,
                            hog_fn_result,
                            schema.team_id,
                            _enabled_webhook_table_names(schema),
                            api_version=effective_api_version,
                        )
                        if not reconcile_result.success:
                            logger.warning(
                                "Failed to reconcile webhook events on schema enable",
                                error=reconcile_result.error,
                                schema_id=str(schema.id),
                            )
                    except Exception as e:
                        logger.warning(
                            "Error reconciling webhook events on schema enable",
                            error=str(e),
                            schema_id=str(schema.id),
                        )

                self._run_temporal_side_effect(reconcile)
        except ValidationError:
            raise
        except Exception as e:
            logger.exception("Failed to create webhook during schema update", error=str(e))
            raise ValidationError(
                "Failed to create webhook. You can set up the webhook manually from the Webhook tab."
            ) from e

    def _handle_cdc_publication_change(
        self,
        instance: ExternalDataSchema,
        source: ExternalDataSource,
        should_sync: bool | None,
        sync_type: str | None,
        leaving_cdc: bool,
        validated_data: dict[str, Any],
    ) -> Callable[[], None] | None:
        """Add/remove the table from the CDC capture set when a schema is toggled, set to CDC, or moved off CDC.

        A removal comes back for the caller to run once the schema is saved. Run before the save, a
        failed save would leave a table that capture still reads out of the publication, and the
        changes made in the meantime would never reach it.
        """
        adapter = get_cdc_adapter(source)
        if not adapter.manages_capture_set(SourceInputsStore.load_settings(source)):
            return None

        _, db_schema, source_table_name = get_postgres_source_location(
            schema_name=instance.name,
            schema_metadata=instance.schema_metadata,
            default_schema=SourceInputsStore.load_settings(source).get("schema"),
        )

        newly_set_to_cdc = (
            sync_type == ExternalDataSchema.SyncType.CDC and instance.sync_type != ExternalDataSchema.SyncType.CDC
        )
        # Add table to capture set when enabling CDC or toggling sync on
        if not leaving_cdc and (newly_set_to_cdc or (should_sync is True and not instance.should_sync)):
            try:
                target = adapter.resolve_target(source)
                adapter.add_table(
                    target,
                    db_schema,
                    source_table_name,
                    read_active_cdc_tables(source.team_id, source.id, target.default_schema),
                )
            except Exception as e:
                raise ValidationError(
                    add_table_failure_message(adapter, e, source, db_schema, source_table_name)
                ) from e
            # Capture skipped the table while it was out of the set, so its buffer has a gap. Without
            # the marker, capture empties the buffer before the new snapshot instead of replaying it.
            instance.sync_type_config.pop(CDC_SNAPSHOT_LANE_KEY, None)

            # Always force a full re-snapshot on re-enable: while removed from the
            # publication the replication slot kept advancing, so any changes made
            # during that window are permanently lost regardless of how short it was.
            # reset_pipeline wipes the warehouse table first — otherwise the snapshot
            # merges current rows over the stale pre-disable ones and never drops deletes.
            if (
                should_sync is True
                and not newly_set_to_cdc
                and not hand_reset_to_capture_if_sync_running(instance, logger)
            ):
                # Mutate in memory only — the locked terminal save in `update()` (which calls this)
                # persists both fields, merging cdc_mode onto the freshly-read config so a concurrent
                # CDC extract activity's writes survive. A separate save here would clobber them. It
                # writes only the columns validated_data names, hence the flag going in there too.
                instance.sync_type_config["cdc_mode"] = "snapshot"
                instance.sync_type_config["reset_pipeline"] = True
                instance.sync_type_config.pop(CDC_RESET_PENDING_KEY, None)
                instance.initial_sync_complete = False
                validated_data["initial_sync_complete"] = False

        # Remove table from capture set when toggling sync off or moving it off CDC. Left in, capture
        # keeps decoding the table's changes only to drop them, and the source keeps streaming them.
        elif leaving_cdc or (should_sync is False and instance.should_sync):
            instance.sync_type_config.pop(CDC_SNAPSHOT_LANE_KEY, None)
            return lambda: _remove_from_capture_set(adapter, source, db_schema, source_table_name)
        return None


def _remove_from_capture_set(adapter: CDCSourceAdapter, source: ExternalDataSource, schema: str, table: str) -> None:
    # Best-effort like `remove_table`, which also covers a source whose connection config cannot be read.
    try:
        target = adapter.resolve_target(source)
    except Exception:
        logger.exception("Failed to read the source to remove a table from CDC", source_id=str(source.id))
        return
    adapter.remove_table(target, schema, table)


class ExternalDataSchemaListSerializer(serializers.ModelSerializer):
    """Trimmed schema representation for the source LIST endpoint.

    The sources list embeds every schema of every source, and a large project can have tens of
    thousands of schemas. This serializer emits only the fields the list consumers read: sync status,
    the sync toggle, sync type, last sync, the latest error, and the synced table's name and row count.
    It skips column metadata, the rest of the sync configuration, and the per-schema SourceRegistry/HogQL
    work that the full `ExternalDataSchemaSerializer` computes, which otherwise dominates the request.
    `sync_type` is kept as a plain stored field (no per-row recompute) because the PostHog Desktop app
    reads it from this list to decide whether a schema needs an update.
    """

    table = serializers.SerializerMethodField(
        read_only=True, help_text="The synced warehouse table (id, name, row_count), or null if not yet synced."
    )
    table_id = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "The id of the warehouse table this schema syncs into. Set before the first sync for a table "
            "the schema already names, such as a migrated one. Null when there is none."
        ),
    )
    status = serializers.SerializerMethodField(read_only=True, help_text="Current sync status for this schema.")
    pending_self_managed_table = serializers.SerializerMethodField(
        read_only=True,
        help_text="Whether this schema is linked to an existing self-managed table that its first sync will import. "
        "Until then the table keeps reading the original bucket.",
    )

    sync_frequency = serializers.SerializerMethodField(
        read_only=True, help_text="How often this table is scheduled to sync, or null if no interval is set."
    )
    last_checked_at = last_checked_at_field()

    class Meta:
        model = ExternalDataSchema
        fields = [
            "id",
            "name",
            "label",
            "should_sync",
            "status",
            "sync_type",
            "last_synced_at",
            "last_checked_at",
            "sync_frequency",
            "latest_error",
            "table",
            "table_id",
            "pending_self_managed_table",
        ]
        read_only_fields = fields

    @extend_schema_field(
        {
            "type": "object",
            "nullable": True,
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "row_count": {"type": "integer", "nullable": True},
            },
        }
    )
    def get_table(self, schema: ExternalDataSchema) -> dict[str, Any] | None:
        table = schema.table
        if table is None or table.deleted:
            return None
        return {"id": str(table.id), "name": table.name, "row_count": table.row_count}

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_table_id(self, schema: ExternalDataSchema) -> uuid.UUID | None:
        return linked_table_id(schema, self.context)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_status(self, schema: ExternalDataSchema) -> str | None:
        return schema_display_status(schema)

    @extend_schema_field(serializers.BooleanField())
    def get_pending_self_managed_table(self, schema: ExternalDataSchema) -> bool:
        ref = self_managed_table_ref(schema)
        return schema.table_id is None and ref is not None and ref.abandon_reason is None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_sync_frequency(self, schema: ExternalDataSchema) -> str | None:
        try:
            return sync_frequency_interval_to_sync_frequency(schema.sync_frequency_interval)
        except ValueError:
            return None

    def to_representation(self, instance: ExternalDataSchema) -> dict[str, Any]:
        ret = super().to_representation(instance)
        ret["latest_error"] = redact_schema_error(instance, self.context)
        if ret.get("enabled_columns") is not None:
            ret["enabled_columns"] = _resolved_saved_enabled_columns(instance)
        return ret


COMPACT_ERROR_MAX_LENGTH = 500
ERROR_REDACTION_VALUES_BY_SOURCE_CONTEXT_KEY = "error_redaction_values_by_source"


def truncate_error(message: str | None, max_length: int = COMPACT_ERROR_MAX_LENGTH) -> str | None:
    if message is None or len(message) <= max_length:
        return message
    return f"{message[:max_length]}… [truncated, {len(message)} characters]"


class ExternalDataSchemaSummarySerializer(serializers.ModelSerializer):
    """One summary row per table, for the compact source responses that agents read.

    It reads only stored schema columns, so it adds no query per row. The error is redacted, then truncated.
    """

    status = serializers.SerializerMethodField(read_only=True, help_text="Current sync status for this table.")
    last_checked_at = last_checked_at_field()
    latest_error = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            f"The latest sync error with secrets redacted, cut to {COMPACT_ERROR_MAX_LENGTH} characters. "
            "Null when the last sync did not fail."
        ),
    )

    class Meta:
        model = ExternalDataSchema
        fields = ["id", "name", "should_sync", "status", "last_synced_at", "last_checked_at", "latest_error"]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_status(self, schema: ExternalDataSchema) -> str | None:
        return schema_display_status(schema)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_latest_error(self, schema: ExternalDataSchema) -> str | None:
        if not schema.latest_error:
            return schema.latest_error
        by_source: dict[uuid.UUID, frozenset[str]] = self.context.get(ERROR_REDACTION_VALUES_BY_SOURCE_CONTEXT_KEY, {})
        secret_values = by_source.get(schema.source_id)
        if secret_values is not None:
            redacted = source_helpers.redact_error_message(schema.latest_error, secret_values)
        else:
            redacted = redact_schema_error(schema, self.context)
        return truncate_error(redacted)


class ExternalDataSchemaCompactSerializer(ExternalDataSchemaSummarySerializer):
    """The compact row of the schemas list: the summary row plus the source it belongs to and its sync type."""

    class Meta(ExternalDataSchemaSummarySerializer.Meta):
        fields = [
            "id",
            "name",
            "source_id",
            "should_sync",
            "live_query_enabled",
            "sync_type",
            "status",
            "last_synced_at",
            "last_checked_at",
            "latest_error",
        ]
        read_only_fields = fields


def error_redaction_values_by_source(schemas: Iterable[ExternalDataSchema]) -> dict[uuid.UUID, frozenset[str]]:
    """The secret values of each source that has a failed table, read with one inputs query for all of them."""
    sources = {schema.source_id: schema.source for schema in schemas if schema.latest_error}
    if not sources:
        return {}
    inputs = SourceInputsStore.load_many(sources.values())
    # A source left out of `inputs` falls back to the per-schema lookup, which handles unreadable inputs.
    return {
        source_id: source_helpers.get_error_redaction_values(source, inputs[source_id])
        for source_id, source in sources.items()
        if source_id in inputs
    }


class ExternalDataSchemaListQuerySerializer(serializers.Serializer):
    compact = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Return one short row per table (id, name, source_id, should_sync, sync_type, status, last_synced_at, "
            "last_checked_at and a truncated latest_error) instead of the full sync configuration. Use it to check table health."
        ),
    )


class SimpleExternalDataSchemaSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExternalDataSchema
        fields = ["id", "name", "label", "should_sync", "last_synced_at", "sync_type"]


def require_history_table_editor(request: Request | None, view: Any, table: DataWarehouseTable) -> None:
    """A history table can carry an access rule of its own, stricter than the one the schema resolves through."""
    if request is None or is_service_auth(request):
        return
    user_access_control = getattr(view, "user_access_control", None)
    if user_access_control is None:
        return
    level = user_access_control.get_user_access_level(table)
    if level is None or not access_level_satisfied_for_resource("warehouse_table", level, "editor"):
        raise PermissionDenied("You do not have editor access to this table's history table.")


def require_companion_table_editor(request: Request | None, view: Any, table: DataWarehouseTable) -> None:
    """Require editor access on a companion history or retained table before a schema edit mutates it."""
    if table.is_history_table:
        require_history_table_editor(request, view, table)
        return
    if request is None or is_service_auth(request):
        return
    user_access_control = getattr(view, "user_access_control", None)
    if user_access_control is None:
        return
    from products.authorization.backend.facade import api as authorization
    from products.authorization.backend.facade.contracts import Parent, Resource, Subject
    from products.authorization.backend.facade.enums import Action, ResourceType

    authorization.reuse_current_rules(user_access_control)
    user_id = getattr(request.user, "id", None)
    subject = Subject(user_id=user_id) if user_id is not None else None
    resource = Resource(
        type=ResourceType.WAREHOUSE_TABLE,
        id=str(table.id),
        project_id=table.team_id,
        created_by_id=table.created_by_id,
        parent=Parent(
            type=ResourceType.EXTERNAL_DATA_SOURCE,
            id=str(table.external_data_source_id) if table.external_data_source_id is not None else None,
        ),
    )
    if not authorization.check(resource=resource, action=Action.EDIT, subject=subject):
        raise PermissionDenied("You do not have editor access to a table affected by this change.")


class WarehouseTableAccessPermission(AccessControlPermission):
    """Resolves a schema's access through the table it syncs.

    No access control rules are written against a schema, so the base class - which looks for rules
    keyed to the object's own id - finds none and lets everything through. Resolve through the table
    instead (whose access falls back to the source via RESOURCE_FALLBACK_MAP), or the source directly
    before the first sync. The required level still comes from the base class: viewer to read, editor
    to write."""

    def has_object_permission(self, request: Request, view, obj: ExternalDataSchema) -> bool:
        # Service credentials (PSAK/TST) are synthetic users UserAccessControl can't evaluate; they're
        # gated by API scope + project membership. Mirror AccessControlPermission.
        if is_service_auth(request):
            return True
        required_level = self._get_required_access_level(request, view)
        if not required_level:
            return True
        level = view.user_access_control.get_user_access_level(obj.table or obj.source)
        if level is None or not access_level_satisfied_for_resource("warehouse_table", level, required_level):
            self.message = f"You do not have {required_level} access to this table."
            return False
        return True


_LOCAL_ONLY_SCHEMA_ACTIONS = frozenset({"cancel", "delete_history_table"})


@extend_schema(extensions={"x-product": "warehouse_sources"})
@extend_schema_view(list=extend_schema(parameters=[ExternalDataSchemaListQuerySerializer]))
class ExternalDataSchemaViewset(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    scope_object = "external_data_source"
    permission_classes = [WarehouseTableAccessPermission]
    scope_object_write_actions = [
        "update",
        "partial_update",
        "patch",
        "destroy",
        "reload",
        "resync",
        "cancel",
        "incremental_fields",
        "delete_data",
        "delete_history_table",
        "destinations",
    ]
    scope_object_read_actions = ["list", "retrieve", "logs"]
    queryset = ExternalDataSchema.objects.all()
    serializer_class = ExternalDataSchemaSerializer
    filter_backends = [filters.SearchFilter]
    search_fields = ["name"]
    ordering = "-created_at"

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # `destinations` reads on GET and writes on PATCH; the action lists can only pick one.
        if self.action == "destinations" and request.method == "GET":
            return ["external_data_source:read"]
        return None

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        # Every change to a schema of a paused source type is refused, so no action can reach its source.
        # Cancelling a run and deleting the history table stay available because they do not connect to it.
        if request.method in SAFE_METHODS or "pk" not in kwargs or self.action in _LOCAL_ONLY_SCHEMA_ACTIONS:
            return
        # The normal lookup, so a missing or restricted schema still answers 404 or 403.
        source_helpers.refuse_if_source_type_paused(self.team_id, self.get_object().source.source_type)

    def check_object_permissions(self, request: Request, obj: Any) -> None:
        super().check_object_permissions(request, obj)
        if request.method not in ("GET", "HEAD", "OPTIONS") and isinstance(obj, ExternalDataSchema):
            if obj.source.is_system_managed:
                raise PermissionDenied("This schema is managed by PostHog and cannot be changed through this API.")

    def _assert_can_resume_destinations(self, schemas: Iterable[ExternalDataSchema]) -> None:
        if is_service_auth(self.request):
            return
        uac = self.user_access_control
        for schema in schemas:
            level = uac.get_user_access_level(schema.table or schema.source)
            if level is None or not access_level_satisfied_for_resource("warehouse_table", level, "editor"):
                raise PermissionDenied("You do not have editor access to every table wired to this destination.")

    @extend_schema(exclude=True)
    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # Schemas are created by source schema discovery, never via the API. ModelViewSet would
        # otherwise route POST here, whose serializer create path skips the api_version guards.
        raise MethodNotAllowed("POST")

    def _is_compact_list(self) -> bool:
        if getattr(self, "action", None) != "list" or getattr(self, "swagger_fake_view", False):
            return False
        cached: bool | None = getattr(self, "_compact_list", None)
        if cached is None:
            query = ExternalDataSchemaListQuerySerializer(data=self.request.query_params)
            query.is_valid(raise_exception=True)
            cached = bool(query.validated_data["compact"])
            self._compact_list = cached
        return cached

    def get_serializer_class(self) -> type[serializers.BaseSerializer]:
        if self._is_compact_list():
            return ExternalDataSchemaCompactSerializer
        return super().get_serializer_class()

    def get_serializer(self, *args: Any, **kwargs: Any) -> serializers.BaseSerializer:
        if "context" not in kwargs:
            kwargs["context"] = self.get_serializer_context()
        if kwargs.get("many") and args:
            context = kwargs["context"]
            if self._is_compact_list():
                schemas = list(args[0])
                args = (schemas, *args[1:])
                context[ERROR_REDACTION_VALUES_BY_SOURCE_CONTEXT_KEY] = error_redaction_values_by_source(schemas)
            else:
                context[PINNED_TABLE_IDS_CONTEXT_KEY] = pinned_table_ids(args[0], self.team_id)
                context[WEBHOOK_ISSUES_CONTEXT_KEY] = webhook_issues(self.team_id, args[0])
        serializer_class = self.get_serializer_class()
        return serializer_class(*args, **kwargs)

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        if getattr(self, "swagger_fake_view", False):
            return context
        if self._is_compact_list():
            # The compact row reads no columns, so it skips building the HogQL database.
            return context
        if self.action == "logs":
            return context
        context["database"] = Database.create_for(team_id=self.team_id, user=cast(User, self.request.user))
        # Only the single-schema retrieve embeds the parent-source summary (see ExternalDataSchemaSerializer.get_source).
        context["include_source"] = self.action == "retrieve"
        # Single-schema responses only, so a list skips the lookup. After a drop, a name means the table was kept.
        context["include_history_table"] = self.action in ("retrieve", "update", "partial_update")
        return context

    def safely_get_queryset(self, queryset: QuerySet[ExternalDataSchema]) -> QuerySet[ExternalDataSchema]:
        # `table__external_data_source` is read on every schema serialization (SimpleTableSerializer
        # derives the dotted HogQL name from it), and `source` by `get_api_version_deprecation` for
        # any schema carrying a version override — join both for all actions to avoid per-row queries.
        queryset = (
            queryset.exclude(deleted=True)
            .prefetch_related("created_by")
            .select_related("source__revenue_analytics_config", "table__external_data_source")
        )
        if self.action == "retrieve":
            # retrieve additionally embeds the table credential.
            queryset = queryset.select_related("table__credential")
        return queryset.order_by(self.ordering)

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if self.action != "list" or is_service_auth(self.request):
            return queryset
        # A schema has no rules of its own, so the generic queryset filtering can't see its access.
        # Resolve each row the way retrieve does and drop the ones the user can't view - otherwise
        # the list serves names and sync metadata for tables and sources they're denied on.
        uac = self.user_access_control
        blocked = uac.blocked_resource_ids_by_scope
        if (
            uac.check_access_level_for_resource("warehouse_table", "viewer")
            and uac.check_access_level_for_resource("external_data_source", "viewer")
            and not blocked.get("warehouse_table")
            and not blocked.get("external_data_source")
        ):
            return queryset

        schemas = list(queryset)
        uac.preload_object_access_controls([schema.table or schema.source for schema in schemas])
        visible = [
            schema.id
            for schema in schemas
            if (level := uac.get_user_access_level(schema.table or schema.source)) is not None
            and access_level_satisfied_for_resource("warehouse_table", level, "viewer")
        ]
        if len(visible) == len(schemas):
            return queryset
        return queryset.filter(id__in=visible)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance: ExternalDataSchema = self.get_object()

        if instance.table:
            instance.table.soft_delete()
        instance.soft_delete()

        # CDC teardown, both best-effort: leaving the table in the publication makes the
        # customer's WAL carry its changes forever, and the buffer files are raw change data
        # nothing will consume — otherwise they sit until the 14-day lifecycle expiry.
        if instance.sync_type == ExternalDataSchema.SyncType.CDC:
            try:
                source = instance.source
                adapter = get_cdc_adapter(source)
                _, db_schema, source_table_name = get_postgres_source_location(
                    schema_name=instance.name,
                    schema_metadata=instance.schema_metadata,
                    default_schema=SourceInputsStore.load_settings(source).get("schema"),
                )
                adapter.remove_table(adapter.resolve_target(source), db_schema, source_table_name)
            except Exception:
                logger.exception("Failed to remove deleted CDC schema from publication", schema_id=str(instance.id))
            purge_buffer_prefix(self.team_id, str(instance.id), logger)

        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=DestinationLinkSerializer,
        responses={200: SchemaDestinationsSerializer},
    )
    @action(methods=["GET", "PATCH"], detail=True, filter_backends=[])
    def destinations(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Read or replace this table's destination override.

        Send `destination_ids: null` to clear the override so the table follows its source again.
        """
        schema = self.get_object()

        if request.method == "GET":
            links = list(
                ExternalDataSchemaDestination.objects.for_team(self.team_id)
                .filter(schema_id=schema.id, enabled=True)
                .exclude(destination__deleted=True)
            )
            overridden = (
                ExternalDataSchemaDestination.objects.for_team(self.team_id).filter(schema_id=schema.id).exists()
            )
            return Response(
                status=status.HTTP_200_OK,
                data=SchemaDestinationsSerializer(
                    {
                        "destination_ids": [str(link.destination_id) for link in links] if overridden else None,
                        "inherits_from_source": not overridden,
                        "effective_destination_ids": [str(d.id) for d in resolve_destinations(schema)],
                    }
                ).data,
            )

        serializer = DestinationLinkSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attached = set_schema_destinations(
            team_id=self.team_id,
            schema_id=schema.id,
            destination_ids=serializer.validated_data["destination_ids"],
            authorize_resume=self._assert_can_resume_destinations,
        )
        return Response(
            status=status.HTTP_200_OK,
            data=SchemaDestinationsSerializer(
                {"destination_ids": attached, "inherits_from_source": attached is None}
            ).data,
        )

    @extend_schema(parameters=[LogEntryRequestSerializer])
    @action(methods=["GET"], detail=True, filter_backends=[], pagination_class=LogEntryPagination)
    def logs(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance: ExternalDataSchema = self.get_object()
        return log_entries_response(self, request, log_source="external_data_jobs", log_source_id=str(instance.id))

    @extend_schema(
        request=None,
        description=(
            "Trigger a sync for the schema using its configured sync method. Most methods keep the "
            "existing warehouse table and add or merge new rows, but a full-refresh schema rebuilds "
            "the whole table on every run. To force a rebuild from the source, use resync."
        ),
        responses={
            200: OpenApiResponse(description="The sync was triggered."),
            400: OpenApiResponse(
                response={
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                },
                description="The sync could not be started.",
            ),
        },
    )
    @action(methods=["POST"], detail=True)
    def reload(self, request: Request, *args: Any, **kwargs: Any):
        instance: ExternalDataSchema = self.get_object()

        refusal = manual_sync_refusal(instance.source)
        if refusal is not None:
            return Response(status=status.HTTP_400_BAD_REQUEST, data={"message": refusal})

        if is_any_external_data_schema_paused(self.team_id):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"message": "Monthly sync limit reached. Please increase your billing limit to resume syncing."},
            )

        request_manual_runs([instance.id], instance.team_id)
        try:
            _trigger_schema_sync(instance)
        except temporalio.service.RPCError as e:
            # Only mark the schema Running once the trigger succeeded: a Running status with no
            # workflow behind it sticks forever (nothing finalizes it) and blocks cancel.
            logger.exception(f"Could not trigger external data job for schema {instance.id}", exc_info=e)
            return Response(
                data={"detail": "Couldn't start the sync. Try again in a few minutes."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except ValidationError:
            # A missing sync frequency is the caller's to fix, so let DRF render the 400 instead of
            # logging it as a failure of ours.
            raise
        except Exception as e:
            logger.exception(f"Could not trigger external data job for schema {instance.id}", exc_info=e)
            raise

        mark_schema_running_unless_halted(instance)
        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        request=None,
        description=(
            "Request a full resync of the schema. For sources that can backfill, this drops the "
            "warehouse table and re-imports every row from the source, so existing data is deleted "
            "first. A webhook-only schema cannot backfill, so it keeps its existing table and "
            "resumes ingestion instead. To sync without requesting a rebuild, use reload."
        ),
        responses={
            200: OpenApiResponse(description="The full resync was triggered."),
            400: OpenApiResponse(
                response={
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                },
                description="The resync could not be started.",
            ),
        },
    )
    @action(methods=["POST"], detail=True)
    def resync(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance: ExternalDataSchema = self.get_object()
        return resync_schema(instance)

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(
                response={
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                },
                description="The running sync was cancelled. v3 pipeline jobs are marked Failed immediately; "
                "for older pipeline versions the cancelled workflow records the final status. When no sync "
                "was actually running but the schema was stuck reporting Running, the schema status is "
                "corrected instead and the response says so.",
            ),
            400: OpenApiResponse(
                response={
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                },
                description="No running sync to cancel, or the sync already finished.",
            ),
        },
    )
    @action(methods=["POST"], detail=True)
    def cancel(self, request: Request, *args: Any, **kwargs: Any):
        instance: ExternalDataSchema = self.get_object()

        latest_running_job = (
            ExternalDataJob.objects.filter(schema_id=instance.pk, team_id=instance.team_id)
            .order_by("-created_at")
            .first()
        )

        if not latest_running_job or latest_running_job.status != "Running" or not latest_running_job.workflow_id:
            job_is_running = latest_running_job is not None and latest_running_job.status == "Running"
            # A schema reporting Running with no running job is stale (e.g. a trigger that never
            # started a run): nothing will ever repaint it, so the stop button is the user's only
            # way out. Mirror the latest job's terminal status. CDC halted markers absorb status
            # updates (see update_external_job_status), so honor them here too.
            if instance.status == ExternalDataSchema.Status.RUNNING and not job_is_running and not instance.cdc_halted:
                if latest_running_job is not None:
                    instance.status = ExternalDataSchema.Status(latest_running_job.status)
                    instance.latest_error = latest_running_job.latest_error
                else:
                    instance.status = ExternalDataSchema.Status.FAILED
                instance.save(update_fields=["status", "latest_error", "updated_at"])
                return Response(
                    data={"detail": "No sync was running. The sync status has been updated."},
                    status=status.HTTP_200_OK,
                )
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"detail": "No running sync to cancel."},
            )

        if latest_running_job.pipeline_version != ExternalDataJob.PipelineVersion.V3:
            # v1/v2: normally the workflow handles the cancellation and writes the job's
            # terminal status itself, so the cancel RPC is the whole operation.
            try:
                cancel_external_data_workflow(latest_running_job.workflow_id)
            except temporalio.service.RPCError as e:
                if e.status != temporalio.service.RPCStatusCode.NOT_FOUND:
                    # Transient RPC failure against a possibly-live workflow. The workflow still
                    # owns the terminal status, so leave the job Running and surface the failure.
                    logger.exception(f"Could not cancel external data workflow for schema {instance.id}", exc_info=e)
                    return Response(
                        status=status.HTTP_400_BAD_REQUEST,
                        data={"detail": "Could not cancel the running sync. Please try again."},
                    )
                # The workflow is already gone (e.g. it was terminated rather than cancelled), so it
                # will never run the cleanup that writes the terminal status - the job and schema
                # would stay stuck on Running forever. Write the Failed status ourselves so the
                # schema unsticks and can be synced again.
                logger.info("cancel_sync_v2_workflow_already_gone", schema_id=str(instance.id))
                update_external_job_status(
                    job_id=str(latest_running_job.id),
                    team_id=instance.team_id,
                    status=ExternalDataJob.Status.FAILED,
                    logger=logger,
                    latest_error="Sync cancelled by user",
                    counts_as_source_failure=False,
                )
            return Response(status=status.HTTP_200_OK)

        # v3: durable marker FIRST. Failed is terminal/absorbing, so the loader's later
        # Completed write and the workflow finally-block write become no-ops.
        model = update_external_job_status(
            job_id=str(latest_running_job.id),
            team_id=instance.team_id,
            status=ExternalDataJob.Status.FAILED,
            logger=logger,
            latest_error="Sync cancelled by user",
            counts_as_source_failure=False,
        )
        if model.status != ExternalDataJob.Status.FAILED:
            # The job reached a different terminal state concurrently (e.g. Completed).
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={"detail": "The sync already finished."},
            )

        try:
            cancel_external_data_workflow(latest_running_job.workflow_id)
        except temporalio.service.RPCError as e:
            if e.status == temporalio.service.RPCStatusCode.NOT_FOUND:
                # v3 loading phase: the extraction workflow already completed while the loader
                # drains batches. The Failed marker above makes the loader skip and clean up.
                logger.info("cancel_sync_workflow_already_finished", schema_id=str(instance.id))
            else:
                # Transient RPC failure against a possibly-live workflow. The Failed marker is
                # already durable (terminal statuses absorb the workflow's later writes, and the
                # v3 loader cleans up off the marker), so the cancel stands - but the workflow
                # may keep running until it finishes on its own, so surface the failure.
                logger.exception("cancel_sync_workflow_cancel_rpc_failed", schema_id=str(instance.id))

        try:
            # Clear the schema's in-flight row counter; nothing will finish it once the job is Failed.
            async_to_sync(finish_row_tracking)(instance.team_id, str(instance.id))
        except Exception as e:
            # Best-effort: the counter is rebuilt from scratch by the next sync.
            logger.exception("cancel_sync_row_tracking_cleanup_failed", schema_id=str(instance.id))
            capture_exception(e)

        return Response(status=status.HTTP_200_OK)

    @action(methods=["DELETE"], detail=True)
    def delete_data(self, request: Request, *args: Any, **kwargs: Any):
        instance: ExternalDataSchema = self.get_object()

        if instance.source.is_direct_query:
            direct_engine_adapter = get_direct_query_engine(instance.source.direct_engine)
            if direct_engine_adapter is not None:
                direct_engine_adapter.hide_table(instance.table)
            instance.should_sync = False
            instance.auto_disabled_at = None
            instance.save(update_fields=["should_sync", "auto_disabled_at", "updated_at"])
            return Response(status=status.HTTP_200_OK)

        # Turn syncing off first, or the next scheduled run rebuilds the deleted table. The serializer
        # also pauses the schedule and takes a CDC table out of the publication. It runs even when
        # should_sync is already false, so a retry after a failed pause pauses the schedule again.
        serializer = self.get_serializer(instance, data={"should_sync": False}, partial=True)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()

        instance.delete_table()

        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        request=None,
        description=(
            "Delete the history table of a CDC schema that no longer writes it, for example after "
            "`cdc_table_mode` moved to `consolidated` or the schema left CDC while keeping it. Deletes the "
            "table and every past row version in it, and cannot be undone. Refused while the schema still "
            "writes the history table, or while a sync of it is still running. Switching back to a mode that "
            "keeps history later starts a new history table."
        ),
        responses={
            204: OpenApiResponse(description="The history table was deleted."),
            400: OpenApiResponse(
                response={
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                },
                description="The schema has no history table to delete, or it can't be deleted yet.",
            ),
            503: OpenApiResponse(
                response={
                    "type": "object",
                    "properties": {"detail": {"type": "string"}},
                },
                description="The history table's files couldn't all be deleted. It stays, so retry the request.",
            ),
        },
    )
    @action(methods=["DELETE"], detail=True, url_path="history_table")
    def delete_history_table(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance: ExternalDataSchema = self.get_object()
        table = registered_history_table(instance)
        if table is None:
            return Response(status=status.HTTP_400_BAD_REQUEST, data={"detail": "This table has no history table."})
        require_history_table_editor(request, self, table)
        try:
            drop_history_table(instance)
        except HistoryTableDropRefusedError as e:
            return Response(status=status.HTTP_400_BAD_REQUEST, data={"detail": str(e)})
        except Exception as e:
            capture_exception(e)
            return Response(
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                data={
                    "detail": "PostHog couldn't delete all of the history table's files. Try again in a few minutes."
                },
            )
        report_history_table_deleted(request.user, instance, trigger="delete_action", request=request)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None)
    @action(methods=["POST"], detail=True)
    def incremental_fields(self, request: Request, *args: Any, **kwargs: Any):
        instance: ExternalDataSchema = self.get_object()
        source: ExternalDataSource = instance.source

        try:
            source_inputs = SourceInputsStore.load(source)
        except UnreadableSourceInputsError:
            return Response(status=status.HTTP_400_BAD_REQUEST, data={"message": UNREADABLE_SOURCE_CONFIG_ERROR})
        if not source_inputs:
            return Response(status=status.HTTP_400_BAD_REQUEST, data={"message": "Missing job inputs"})

        if not source.source_type:
            return Response(status=status.HTTP_400_BAD_REQUEST, data={"message": "Missing source type"})

        source_type_key = known_source_key(source.source_type)

        new_source = SourceRegistry.get_source(source_type_key)
        executor = get_executor(self.team_id)
        try:
            config = new_source.parse_config(source_inputs)
        except (UndecryptedConfigError, ConfigValueError):
            return Response(status=status.HTTP_400_BAD_REQUEST, data={"message": UNREADABLE_SOURCE_CONFIG_ERROR})

        effective_api_version = new_source.resolve_api_version(instance.api_version or source.api_version)
        try:
            # Discovery can't report a pinned schema, and a source-wide check can fail where the sync
            # works, for example when the key can't list the bucket root. The source checks access to
            # the schema's own data instead.
            pinned_schema = describe_pinned(executor, source_type_key, config, instance)
        except Exception as e:
            return _discovery_error_response(new_source, e)
        if pinned_schema is not None:
            schemas = [pinned_schema]
        else:
            try:
                credentials_valid, credentials_error = executor.validate(
                    source_type_key, config, self.team_id, schema_name=instance.name, api_version=effective_api_version
                )
            except Exception as e:
                credentials_valid, credentials_error = source_helpers._credentials_validation_failed(
                    new_source, self.team_id, e
                )
            if not credentials_valid:
                return Response(
                    status=status.HTTP_400_BAD_REQUEST,
                    data={"message": credentials_error or "Invalid credentials"},
                )

            stored_resource_id = (
                (instance.schema_metadata or {}).get(SCHEMA_RESOURCE_ID_METADATA_KEY)
                if new_source.uses_stable_schema_resource_ids
                else None
            )
            try:
                schemas = executor.discover_schemas(
                    source_type_key, config, self.team_id, names=[instance.name], api_version=effective_api_version
                )
                # A stored resource id can outlive the stored name after an upstream rename. Discover every
                # schema only when the name lookup misses that id, so an unrenamed schema keeps the cheap
                # filtered discovery.
                if stored_resource_id is not None:
                    found = discovered_schema_finder(schemas)(instance.name, instance.schema_metadata)
                    found_resource_id = (
                        (found.schema_metadata or {}).get(SCHEMA_RESOURCE_ID_METADATA_KEY) if found else None
                    )
                    if str(found_resource_id) != str(stored_resource_id):
                        schemas = executor.discover_schemas(
                            source_type_key, config, self.team_id, names=None, api_version=effective_api_version
                        )
            except Exception as e:
                return _discovery_error_response(new_source, e)

        if not schemas:
            return Response(
                data={
                    "message": f"Could not discover schema {instance.name}. The connection may be missing SELECT or "
                    "schema access privileges, or discovery may not support this relation type. Check that the "
                    "relation exists, restore read privileges, or expose it as a supported table or view, then try again."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Not every source honors the `names` filter (e.g. Slack returns all schemas regardless), so
        # `schemas` may contain unrelated tables in any order. Pick the one that matches this schema
        # instead of trusting `schemas[0]`, whose metadata could belong to a different table.
        schema = discovered_schema_finder(schemas)(instance.name, instance.schema_metadata)
        if schema is None:
            return Response(
                status=status.HTTP_400_BAD_REQUEST, data={"message": f"Schema with name {instance.name} not found"}
            )
        # The form keeps a configured cursor, so it needs no recommendation.
        if not instance.incremental_field:
            apply_stored_suggestion(schema, instance.sync_type_config, team=self.team, schema_id=str(instance.id))

        # job_inputs is an EncryptedJSONField: booleans round-trip as "True"/"False"
        # strings, so bool(...) would treat "False" as truthy. str_to_bool decodes both.
        source_cdc_enabled = str_to_bool(SourceInputsStore.load_settings(source).get("cdc_enabled"))
        source_impl = SourceRegistry.get_source(source.source_type)
        cdc_available = schema.supports_cdc if source_cdc_enabled else None
        # xmin is source-capability-gated, mirroring the database_schema endpoint.
        xmin_available = schema.supports_xmin if source_impl.supports_xmin else None

        data = {
            "incremental_fields": schema.incremental_fields,
            "incremental_available": schema.supports_incremental,
            "append_available": schema.supports_append,
            "cdc_available": cdc_available,
            "xmin_available": xmin_available,
            "incremental_history_available": is_incremental_history_enabled_for_team(self.team)
            and source_impl.supports_incremental_history,
            # The form shows these on the history options, so a choice the next sync would refuse isn't offered.
            "incremental_history_unavailable_reason": history_destinations_refusal(
                instance.team_id, instance.id, history_only=False
            ),
            "history_only_unavailable_reason": history_destinations_refusal(
                instance.team_id, instance.id, history_only=True
            ),
            "full_refresh_available": not schema.webhook_only,
            "supports_webhooks": schema.supports_webhooks,
            "webhook_only": schema.webhook_only,
            "available_columns": [
                {
                    "field": col_name,
                    "label": col_name,
                    "type": col_type,
                    "nullable": nullable,
                    "sensitivity": classify_column_sensitivity(col_name, col_type),
                }
                for col_name, col_type, nullable in schema.columns
            ],
            "detected_primary_keys": schema.detected_primary_keys,
            "primary_key_detection_supported": source_impl.detects_primary_keys,
        }

        return Response(status=status.HTTP_200_OK, data=data)
