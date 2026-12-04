"""Show which recent warehouse records pass a source filter. Creates no signals, calls no AI and moves no cursor."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import structlog
from pydantic import JsonValue

from posthog.schema import HogQLQueryResponse

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import DatabaseField
from posthog.hogql.errors import ExposedHogQLError, TableAccessDeniedError
from posthog.hogql.parser import parse_expr
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.visitor import clone_expr

from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.errors import ExposedCHQueryError
from posthog.models import Team, User

from products.signals.backend.emission.fetchers.data_warehouse import FILTER_SOURCE_ALIAS, scope_ids_from_source_config
from products.signals.backend.emission.registry import (
    PreviewRecordDisplay,
    SignalSourceTableConfig,
    get_signal_config,
    signal_configs_for,
    warehouse_source_types_for,
)
from products.signals.backend.filter_expression import FilterExpression, FilterValidationError
from products.signals.backend.filter_recipes import WarehouseFilterBindings
from products.signals.backend.models import SignalSourceConfig
from products.signals.backend.source_filters import SourceFilterPreviewStatus, WritableSource, writable_source
from products.warehouse_sources.backend.facade import api as warehouse_sources

logger = structlog.get_logger(__name__)

PREVIEW_LOOKBACK_DAYS = 7
PREVIEW_SAMPLE_LIMIT = 10
PREVIEW_TIMEOUT_S = 20
PREVIEW_MAX_CONDITIONS = 8
PREVIEW_MAX_TABLES = 20

_RECORD_ID = "__preview_id"
_RECORD_IDENTIFIER = "__preview_identifier"
_RECORD_TITLE = "__preview_title"
_RECORD_URL = "__preview_url"
_PASSES = "__preview_passes"
_MALFORMED = "__preview_malformed"
_CREATED_AT = "__preview_created_at"
_CONDITION_PREFIX = "__preview_condition_"
_FIELD_PREFIX = "__preview_field_"
_OLDEST = datetime.min.replace(tzinfo=UTC)


def preview_supported(source_product: str, source_type: str) -> bool:
    configs = signal_configs_for(source_product, source_type)
    return bool(configs) and all(config.preview_record is not None for config in configs)


@frozen
class PreviewRecord:
    id: str
    identifier: str | None
    title: str | None
    url: str | None
    created_at: datetime | None
    passes: bool
    malformed: bool
    fields: dict[str, JsonValue]
    failed_conditions: tuple[str, ...] | None


@frozen
class SourceFilterPreview:
    status: SourceFilterPreviewStatus
    error: str | None
    catalog_version: int
    lookback_days: int
    error_code: str | None = None
    error_start: int | None = None
    error_end: int | None = None
    total_count: int = 0
    passing_count: int = 0
    malformed_count: int = 0
    passing: tuple[PreviewRecord, ...] = ()
    excluded: tuple[PreviewRecord, ...] = ()
    skipped_table_count: int = 0

    @property
    def excluded_count(self) -> int:
        return self.total_count - self.passing_count


@frozen
class _EmittingSchema:
    table_id: UUID | None
    config: SignalSourceTableConfig
    last_synced_at: datetime | None


@frozen
class _PreviewTable:
    name: str
    config: SignalSourceTableConfig
    record: PreviewRecordDisplay
    last_synced_at: datetime | None


@frozen
class _TableBranch:
    table_chain: tuple[str, ...]
    where: ast.Expr
    passes: ast.Expr
    malformed: ast.Expr
    sample_columns: tuple[ast.Alias, ...]
    field_names: tuple[str, ...]

    def select(self, columns: Sequence[ast.Alias]) -> ast.SelectQuery:
        return ast.SelectQuery(
            select=[clone_expr(column) for column in columns],
            select_from=ast.JoinExpr(table=ast.Field(chain=[*self.table_chain]), alias=FILTER_SOURCE_ALIAS),
            where=clone_expr(self.where),
        )

    def counted_columns(self) -> list[ast.Alias]:
        return [ast.Alias(alias=_PASSES, expr=self.passes), ast.Alias(alias=_MALFORMED, expr=self.malformed)]


def preview_source_filter(
    *,
    team: Team,
    user: User,
    source_product: str,
    source_type: str,
    expression: str,
    scope_ids: list[str] | None = None,
) -> SourceFilterPreview:
    """Evaluate an unsaved expression against the records emission would read over the lookback window.

    `scope_ids` replaces the source's saved allowlist when it is not None. Pass validated, stripped ids.

    Raises `FilterValidationError("not_available")` when this organization cannot write the source's filter.
    The query runs as `user`, under warehouse access control, unlike emission, which reads as the system.
    """
    source = writable_source(
        organization_id=str(team.organization_id), source_product=source_product, source_type=source_type
    )
    if not preview_supported(source_product, source_type):
        raise FilterValidationError("not_available", "Filters cannot be previewed for this source.")

    def outcome(status: SourceFilterPreviewStatus, error: str | None = None) -> SourceFilterPreview:
        return SourceFilterPreview(
            status=status, error=error, catalog_version=source.catalog_version, lookback_days=PREVIEW_LOOKBACK_DAYS
        )

    try:
        filter_conditions = FilterExpression(expression, source.field_types).conditions()
    except FilterValidationError as error:
        return replace(
            outcome(SourceFilterPreviewStatus.INVALID_EXPRESSION, str(error)),
            error_code=error.code,
            error_start=error.start,
            error_end=error.end,
        )
    if filter_conditions is not None and len(filter_conditions) > PREVIEW_MAX_CONDITIONS:
        filter_conditions = None

    schemas = _emitting_schemas(team.pk, source_product, source_type)
    if not schemas:
        return outcome(SourceFilterPreviewStatus.NOT_CONNECTED)
    table_keys = warehouse_sources.all_queryable_table_keys(team.pk)
    # `preview_supported` already checked that every emitting table has a display spec.
    tables = [
        _PreviewTable(
            name=table_keys[schema.table_id].queryable_key,
            config=schema.config,
            record=record,
            last_synced_at=schema.last_synced_at,
        )
        for schema in schemas
        if schema.table_id is not None
        and schema.table_id in table_keys
        and (record := schema.config.preview_record) is not None
    ]
    if not tables:
        return outcome(SourceFilterPreviewStatus.NOT_SYNCED)
    # The most recently synced tables hold the freshest records. The name sort breaks ties deterministically.
    tables.sort(key=lambda table: table.name)
    tables.sort(key=lambda table: table.last_synced_at or _OLDEST, reverse=True)

    source_config = (
        SignalSourceConfig.objects.filter(team_id=team.pk, source_product=source_product, source_type=source_type)
        .values_list("config", flat=True)
        .first()
    )
    database = Database.create_for(team=team, user=user)
    try:
        preview = _preview_tables(
            team,
            user,
            database,
            source,
            tables[:PREVIEW_MAX_TABLES],
            expression,
            filter_conditions,
            source_config,
            scope_ids,
        )
    except TableAccessDeniedError:
        return outcome(SourceFilterPreviewStatus.ACCESS_DENIED)
    except FilterValidationError as error:
        return outcome(SourceFilterPreviewStatus.INCOMPATIBLE_TABLE, str(error))
    except Exception as error:
        logger.warning(
            "signals.source_filter_preview.query_failed",
            team_id=team.pk,
            source_product=source_product,
            source_type=source_type,
            error_type=type(error).__name__,
        )
        # Other errors can carry generated SQL, so only an exposed error reaches the caller as written.
        exposed = isinstance(error, ExposedHogQLError | ExposedCHQueryError)
        return outcome(SourceFilterPreviewStatus.QUERY_FAILED, str(error) if exposed else "The preview could not run.")
    return replace(preview, skipped_table_count=max(len(tables) - PREVIEW_MAX_TABLES, 0))


def _emitting_schemas(team_id: int, source_product: str, source_type: str) -> list[_EmittingSchema]:
    """The team's syncing schemas whose rows become this source's signals, each with its emission config."""
    warehouse_source_types = warehouse_source_types_for(source_product, source_type)
    matched: list[_EmittingSchema] = []
    for warehouse_source in warehouse_sources.list_sources(team_id):
        if warehouse_source.source_type not in warehouse_source_types:
            continue
        for schema in warehouse_sources.list_schemas_for_source(warehouse_source.id, team_id):
            config = get_signal_config(warehouse_source.source_type, schema.name)
            if (
                schema.should_sync
                and config is not None
                and (config.source_product, config.source_type) == (source_product, source_type)
            ):
                matched.append(
                    _EmittingSchema(table_id=schema.table_id, config=config, last_synced_at=schema.last_synced_at)
                )
    return matched


def _record_selects(record: PreviewRecordDisplay) -> list[ast.Alias]:
    return [
        ast.Alias(alias=_RECORD_ID, expr=ast.Call(name="toString", args=[parse_expr(record.id)])),
        ast.Alias(alias=_RECORD_IDENTIFIER, expr=parse_expr(record.identifier)),
        ast.Alias(alias=_RECORD_TITLE, expr=parse_expr(record.title)),
        ast.Alias(alias=_RECORD_URL, expr=parse_expr(record.url)),
    ]


def _table_branch(
    database: Database,
    source: WritableSource,
    table: _PreviewTable,
    expression: str,
    filter_conditions: tuple[str, ...] | None,
    source_config: object,
    scope_ids_override: list[str] | None,
) -> _TableBranch:
    columns = {
        name: field for name, field in database.get_table(table.name).fields.items() if isinstance(field, DatabaseField)
    }
    bindings = WarehouseFilterBindings(source.bundle, columns, source_alias=FILTER_SOURCE_ALIAS)
    predicate = bindings.predicate(expression)
    passes: ast.Expr = predicate.matches if predicate is not None else ast.Constant(value=True)
    malformed: ast.Expr = predicate.malformed if predicate is not None else ast.Constant(value=False)

    config = table.config
    conditions: list[ast.Expr] = [
        parse_expr(
            "{created_at} > now() - toIntervalDay({days})",
            placeholders={
                "created_at": parse_expr(config.partition_expression),
                "days": ast.Constant(value=PREVIEW_LOOKBACK_DAYS),
            },
        )
    ]
    if config.where_clause:
        conditions.append(parse_expr(config.where_clause))
    if config.emittable_where:
        conditions.append(parse_expr(config.emittable_where))
    scope_ids = (
        scope_ids_from_source_config(config, source_config) if scope_ids_override is None else scope_ids_override
    )
    if scope_ids and config.scope_field:
        conditions.append(
            parse_expr(
                "{scope} IN {scope_ids}",
                placeholders={
                    "scope": parse_expr(config.scope_field),
                    "scope_ids": ast.Tuple(exprs=[ast.Constant(value=scope_id) for scope_id in scope_ids]),
                },
            )
        )

    field_selects = [
        ast.Alias(
            alias=f"{_FIELD_PREFIX}{name}",
            # A malformed value would raise if read, so it reads as missing: null, or empty for an array.
            expr=ast.Call(
                name="if",
                args=[
                    clone_expr(projection.invalid),
                    ast.Array(exprs=[]) if projection.field.type == "array<string>" else ast.Constant(value=None),
                    clone_expr(projection.value),
                ],
            ),
        )
        for name, projection in bindings.projections.items()
    ]
    condition_predicates = [bindings.predicate(condition) for condition in filter_conditions or ()]
    condition_selects = [
        ast.Alias(
            alias=f"{_CONDITION_PREFIX}{index}",
            expr=condition.matches if condition is not None else ast.Constant(value=True),
        )
        for index, condition in enumerate(condition_predicates)
    ]
    return _TableBranch(
        table_chain=tuple(table.name.split(".")),
        where=ast.And(exprs=conditions),
        passes=passes,
        malformed=malformed,
        sample_columns=(
            *_record_selects(table.record),
            ast.Alias(alias=_CREATED_AT, expr=parse_expr(config.partition_expression)),
            ast.Alias(alias=_PASSES, expr=clone_expr(passes)),
            ast.Alias(alias=_MALFORMED, expr=clone_expr(malformed)),
            *condition_selects,
            *field_selects,
        ),
        field_names=tuple(bindings.projections),
    )


def _union(queries: list[ast.SelectQuery]) -> ast.JoinExpr:
    # ClickHouse casts each UNION ALL column to the common supertype of its branches, so a column that is
    # Nullable in one table and not in another still lines up. Every branch selects the same aliases in the same order.
    return ast.JoinExpr(table=ast.SelectSetQuery.create_from_queries(queries, "UNION ALL"))


def _preview_tables(
    team: Team,
    user: User,
    database: Database,
    source: WritableSource,
    tables: list[_PreviewTable],
    expression: str,
    filter_conditions: tuple[str, ...] | None,
    source_config: object,
    scope_ids_override: list[str] | None,
) -> SourceFilterPreview:
    """Run one counts query and one samples query, each over a UNION ALL with one branch per table."""
    branches = [
        _table_branch(database, source, table, expression, filter_conditions, source_config, scope_ids_override)
        for table in tables
    ]

    counts_query = ast.SelectQuery(
        select=[
            ast.Call(name="count", args=[]),
            ast.Call(name="countIf", args=[ast.Field(chain=[_PASSES])]),
            ast.Call(name="countIf", args=[ast.Field(chain=[_MALFORMED])]),
        ],
        select_from=_union([branch.select(branch.counted_columns()) for branch in branches]),
    )
    counts = _execute(team, user, database, counts_query)
    total, passing, malformed_count = counts.results[0] if counts.results else (0, 0, 0)

    samples_query = ast.SelectQuery(
        select=[ast.Field(chain=[column.alias]) for column in branches[0].sample_columns],
        select_from=_union([branch.select(branch.sample_columns) for branch in branches]),
        order_by=[ast.OrderExpr(expr=ast.Field(chain=[_CREATED_AT]), order="DESC")],
        limit_by=ast.LimitByExpr(n=ast.Constant(value=PREVIEW_SAMPLE_LIMIT), exprs=[ast.Field(chain=[_PASSES])]),
    )
    samples = _execute(team, user, database, samples_query)
    field_names = list(branches[0].field_names)
    records = [_record(row, filter_conditions, field_names) for row in samples.results or []]
    return SourceFilterPreview(
        status=SourceFilterPreviewStatus.OK,
        error=None,
        catalog_version=source.catalog_version,
        lookback_days=PREVIEW_LOOKBACK_DAYS,
        total_count=int(total),
        passing_count=int(passing),
        malformed_count=int(malformed_count),
        passing=tuple(record for record in records if record.passes),
        excluded=tuple(record for record in records if not record.passes),
    )


def _execute(
    team: Team, user: User, database: Database, query: ast.SelectQuery | ast.SelectSetQuery
) -> HogQLQueryResponse:
    with tags_context(product=Product.SIGNALS, feature=Feature.QUERY, team_id=team.pk):
        return execute_hogql_query(
            query=query,
            team=team,
            user=user,
            query_type="SignalSourceFilterPreview",
            context=HogQLContext(team_id=team.pk, database=database, user=user),
            workload=Workload.ONLINE,
            settings=HogQLGlobalSettings(max_execution_time=PREVIEW_TIMEOUT_S),
        )


def _record(row: tuple[object, ...], conditions: tuple[str, ...] | None, field_names: list[str]) -> PreviewRecord:
    record_id, identifier, title, url, created_at, passes, malformed, *values = row
    condition_count = len(conditions or ())
    condition_values, field_values = values[:condition_count], values[condition_count:]
    failed_conditions = (
        None
        if passes or conditions is None
        else tuple(condition for condition, met in zip(conditions, condition_values) if not met)
    )
    return PreviewRecord(
        id=str(record_id),
        identifier=None if identifier is None else str(identifier),
        title=None if title is None else str(title),
        url=None if url is None else str(url),
        created_at=created_at if isinstance(created_at, datetime) else None,
        passes=bool(passes),
        malformed=bool(malformed),
        fields={name: cast(JsonValue, value) for name, value in zip(field_names, field_values)},
        failed_conditions=failed_conditions,
    )
