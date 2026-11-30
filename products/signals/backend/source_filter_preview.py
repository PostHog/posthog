"""Show which recent warehouse records pass a source filter. Creates no signals, calls no AI and moves no cursor."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast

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
from products.signals.backend.emission.registry import SignalSourceTableConfig
from products.signals.backend.enums import SignalSourceProduct, SignalSourceType
from products.signals.backend.filter_expression import FilterExpression, FilterValidationError
from products.signals.backend.filter_recipes import WarehouseFilterBindings
from products.signals.backend.models import SignalSourceConfig
from products.signals.backend.source_filter_guard import (
    SavedSourceFilters,
    SourceFilterFields,
    bind_source_filters,
    emitter_fields,
    physical_columns,
)
from products.signals.backend.source_filters import (
    SourceFilterPreviewStatus,
    WritableSource,
    source_filters_flag_enabled,
    writable_source,
)
from products.signals.backend.warehouse_source_filters import (
    EmittingTable,
    emitting_schemas,
    emitting_tables,
    filterable_configs,
)

logger = structlog.get_logger(__name__)

PREVIEW_LOOKBACK_DAYS = 7
PREVIEW_SAMPLE_LIMIT = 10
PREVIEW_TIMEOUT_S = 20
PREVIEW_MAX_CONDITIONS = 8

_PASSES = "__preview_passes"
_MALFORMED = "__preview_malformed"
_CREATED_AT = "__preview_created_at"
_CONDITION_PREFIX = "__preview_condition_"
_FIELD_PREFIX = "__preview_field_"
_OLDEST = datetime.min.replace(tzinfo=UTC)


@frozen
class PreviewRecordColumns:
    id: str
    identifier: str
    title: str
    url: str


# The columns that identify a record to a person. A source without an entry has no preview.
_RECORD_COLUMNS: Mapping[tuple[str, str], PreviewRecordColumns] = {
    (SignalSourceProduct.LINEAR, SignalSourceType.ISSUE): PreviewRecordColumns(
        id="id", identifier="identifier", title="title", url="url"
    ),
}


def preview_supported(source_product: str, source_type: str) -> bool:
    return (source_product, source_type) in _RECORD_COLUMNS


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
    # For an excluded record of a `filters` preview, the positions of the properties it does not pass.
    failed_properties: tuple[int, ...] | None = None


@frozen
class SourceFilterPreview:
    status: SourceFilterPreviewStatus
    error: str | None
    # None for a `filters` preview, which reads no catalog.
    catalog_version: int | None
    lookback_days: int
    error_code: str | None = None
    error_start: int | None = None
    error_end: int | None = None
    total_count: int = 0
    passing_count: int = 0
    malformed_count: int = 0
    passing: tuple[PreviewRecord, ...] = ()
    excluded: tuple[PreviewRecord, ...] = ()

    @property
    def excluded_count(self) -> int:
        return self.total_count - self.passing_count


@frozen
class _PreviewInputs:
    tables: tuple[EmittingTable, ...]
    # The source's saved config, which holds its allowlist.
    source_config: object
    database: Database


def _preview_inputs(
    team: Team, user: User, source_product: str, source_type: str
) -> _PreviewInputs | SourceFilterPreviewStatus:
    """What a preview reads, or the status that says why there is nothing to read."""
    schemas = emitting_schemas(team.pk, source_product, source_type)
    if not schemas:
        return SourceFilterPreviewStatus.NOT_CONNECTED
    tables = emitting_tables(team.pk, schemas)
    if not tables:
        return SourceFilterPreviewStatus.NOT_SYNCED
    source_config = (
        SignalSourceConfig.objects.filter(team_id=team.pk, source_product=source_product, source_type=source_type)
        .values_list("config", flat=True)
        .first()
    )
    return _PreviewInputs(
        tables=tuple(tables), source_config=source_config, database=Database.create_for(team=team, user=user)
    )


def _query_failure(error: Exception, team: Team, source_product: str, source_type: str) -> str:
    logger.warning(
        "signals.source_filter_preview.query_failed",
        team_id=team.pk,
        source_product=source_product,
        source_type=source_type,
        error_type=type(error).__name__,
    )
    # Other errors can carry generated SQL, so only an exposed error reaches the caller as written.
    exposed = isinstance(error, ExposedHogQLError | ExposedCHQueryError)
    return str(error) if exposed else "The preview could not run."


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
    record_columns = _RECORD_COLUMNS.get((source_product, source_type))
    if record_columns is None:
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

    inputs = _preview_inputs(team, user, source_product, source_type)
    if isinstance(inputs, SourceFilterPreviewStatus):
        return outcome(inputs)
    database, source_config = inputs.database, inputs.source_config
    previews: list[SourceFilterPreview] = []
    for table in inputs.tables:
        try:
            previews.append(
                _preview_table(
                    team,
                    user,
                    database,
                    source,
                    record_columns,
                    table,
                    expression,
                    filter_conditions,
                    source_config,
                    scope_ids,
                )
            )
        except TableAccessDeniedError:
            return outcome(SourceFilterPreviewStatus.ACCESS_DENIED)
        except FilterValidationError as error:
            return outcome(SourceFilterPreviewStatus.INCOMPATIBLE_TABLE, str(error))
        except Exception as error:
            return outcome(
                SourceFilterPreviewStatus.QUERY_FAILED, _query_failure(error, team, source_product, source_type)
            )
    return _combine(source.catalog_version, previews)


def _window(config: SignalSourceTableConfig, source_config: object, scope_ids_override: list[str] | None) -> ast.Expr:
    """The records emission would read from one table over the lookback window, before any saved filter."""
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
    return ast.And(exprs=conditions)


def _source_table(table: EmittingTable) -> ast.JoinExpr:
    return ast.JoinExpr(table=ast.Field(chain=[*table.name.split(".")]), alias=FILTER_SOURCE_ALIAS)


def _preview_table(
    team: Team,
    user: User,
    database: Database,
    source: WritableSource,
    record_columns: PreviewRecordColumns,
    table: EmittingTable,
    expression: str,
    filter_conditions: tuple[str, ...] | None,
    source_config: object,
    scope_ids_override: list[str] | None,
) -> SourceFilterPreview:
    columns = {
        name: field for name, field in database.get_table(table.name).fields.items() if isinstance(field, DatabaseField)
    }
    bindings = WarehouseFilterBindings(source.bundle, columns, source_alias=FILTER_SOURCE_ALIAS)
    predicate = bindings.predicate(expression)
    passes: ast.Expr = predicate.matches if predicate is not None else ast.Constant(value=True)
    malformed: ast.Expr = predicate.malformed if predicate is not None else ast.Constant(value=False)

    config = table.config
    where = _window(config, source_config, scope_ids_override)

    def source_table() -> ast.JoinExpr:
        return _source_table(table)

    counts_query = ast.SelectQuery(
        select=[
            ast.Call(name="count", args=[]),
            ast.Call(name="countIf", args=[clone_expr(passes)]),
            ast.Call(name="countIf", args=[clone_expr(malformed)]),
        ],
        select_from=source_table(),
        where=clone_expr(where),
    )
    counts = _execute(team, user, database, counts_query)
    total, passing, malformed_count = counts.results[0] if counts.results else (0, 0, 0)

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
    samples_query = ast.SelectQuery(
        select=[
            ast.Call(name="toString", args=[ast.Field(chain=[record_columns.id])]),
            ast.Field(chain=[record_columns.identifier]),
            ast.Field(chain=[record_columns.title]),
            ast.Field(chain=[record_columns.url]),
            ast.Alias(alias=_CREATED_AT, expr=parse_expr(config.partition_expression)),
            ast.Alias(alias=_PASSES, expr=clone_expr(passes)),
            ast.Alias(alias=_MALFORMED, expr=clone_expr(malformed)),
            *condition_selects,
            *field_selects,
        ],
        select_from=source_table(),
        where=clone_expr(where),
        order_by=[ast.OrderExpr(expr=ast.Field(chain=[_CREATED_AT]), order="DESC")],
        limit_by=ast.LimitByExpr(n=ast.Constant(value=PREVIEW_SAMPLE_LIMIT), exprs=[ast.Field(chain=[_PASSES])]),
    )
    samples = _execute(team, user, database, samples_query)
    field_names = list(bindings.projections)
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


def _combine(catalog_version: int | None, previews: list[SourceFilterPreview]) -> SourceFilterPreview:
    def newest(records: list[PreviewRecord]) -> tuple[PreviewRecord, ...]:
        ordered = sorted(records, key=lambda record: record.created_at or _OLDEST, reverse=True)
        return tuple(ordered[:PREVIEW_SAMPLE_LIMIT])

    return SourceFilterPreview(
        status=SourceFilterPreviewStatus.OK,
        error=None,
        catalog_version=catalog_version,
        lookback_days=PREVIEW_LOOKBACK_DAYS,
        total_count=sum(preview.total_count for preview in previews),
        passing_count=sum(preview.passing_count for preview in previews),
        malformed_count=sum(preview.malformed_count for preview in previews),
        passing=newest([record for preview in previews for record in preview.passing]),
        excluded=newest([record for preview in previews for record in preview.excluded]),
    )


_SAMPLE_VALUE_MAX_LENGTH = 200
# A filter that names something the table lacks fits other tables of the source, so it is the table that is wrong.
_TABLE_ERROR_CODES = frozenset({"unknown_field", "unresolved"})


@frozen
class _Sample:
    id: str
    title: str | None
    url: str | None


def _sample(team_id: int, config: SignalSourceTableConfig, record: dict[str, object]) -> _Sample | None:
    """Identify a sampled row the way its signal would, by running the source's emitter on it.

    None for a row the emitter skips, which never becomes a signal.
    """
    try:
        output = config.emitter(team_id, dict(record))
    except (KeyError, TypeError, ValueError):
        # Emission fails on this row too, so show it by the first field the source reads.
        return _Sample(id=str(next(iter(record.values()), "")), title=None, url=None)
    if output is None:
        return None
    return _Sample(
        id=output.source_id,
        title=output.description.split("\n", 1)[0][:_SAMPLE_VALUE_MAX_LENGTH] or None,
        url=next(
            (
                value
                for value in output.extra.values()
                if isinstance(value, str) and value.startswith(("http://", "https://"))
            ),
            None,
        ),
    )


def _sample_value(value: object) -> JsonValue:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list | tuple):
        return [str(item)[:_SAMPLE_VALUE_MAX_LENGTH] for item in value[:PREVIEW_SAMPLE_LIMIT]]
    return str(value)[:_SAMPLE_VALUE_MAX_LENGTH]


def _preview_table_filters(
    team: Team,
    user: User,
    database: Database,
    table: EmittingTable,
    saved: SavedSourceFilters,
    source_config: object,
    scope_ids_override: list[str] | None,
) -> SourceFilterPreview:
    config = table.config
    emitter_exprs = emitter_fields(config.fields)
    bound = bind_source_filters(
        saved,
        SourceFilterFields(
            emitter_fields=emitter_exprs, columns=physical_columns(database.get_table(table.name).fields)
        ),
        team=team,
        source_alias=FILTER_SOURCE_ALIAS,
    )
    where = _window(config, source_config, scope_ids_override)
    counts = _execute(
        team,
        user,
        database,
        ast.SelectQuery(
            select=[ast.Call(name="count", args=[]), ast.Call(name="countIf", args=[clone_expr(bound.matches)])],
            select_from=_source_table(table),
            where=clone_expr(where),
        ),
    )
    total, passing = counts.results[0] if counts.results else (0, 0)

    # The emitter fields are selected as the fetcher selects them, so the emitter reads the row it would read.
    read_columns = sorted(bound.referenced_fields - set(emitter_exprs))
    samples = _execute(
        team,
        user,
        database,
        ast.SelectQuery(
            select=[
                *[parse_expr(select_field) for select_field in config.fields],
                ast.Alias(alias=_CREATED_AT, expr=parse_expr(config.partition_expression)),
                ast.Alias(alias=_PASSES, expr=clone_expr(bound.matches)),
                *[
                    ast.Alias(alias=f"{_CONDITION_PREFIX}{index}", expr=condition)
                    for index, condition in enumerate(bound.conditions)
                ],
                *[
                    ast.Alias(alias=f"{_FIELD_PREFIX}{name}", expr=ast.Field(chain=[FILTER_SOURCE_ALIAS, name]))
                    for name in read_columns
                ],
            ],
            select_from=_source_table(table),
            where=clone_expr(where),
            order_by=[ast.OrderExpr(expr=ast.Field(chain=[_CREATED_AT]), order="DESC")],
            limit_by=ast.LimitByExpr(n=ast.Constant(value=PREVIEW_SAMPLE_LIMIT), exprs=[ast.Field(chain=[_PASSES])]),
        ),
    )
    read_fields = sorted(bound.referenced_fields & set(emitter_exprs))
    records: list[PreviewRecord] = []
    for row in samples.results or []:
        record: dict[str, object] = dict(zip(samples.columns or [], row))
        created_at = record.pop(_CREATED_AT, None)
        passes = bool(record.pop(_PASSES, False))
        met = [bool(record.pop(f"{_CONDITION_PREFIX}{index}", False)) for index in range(len(bound.conditions))]
        values = {name: _sample_value(record.pop(f"{_FIELD_PREFIX}{name}", None)) for name in read_columns}
        sample = _sample(team.pk, config, record)
        if sample is None:
            continue
        values.update({name: _sample_value(record.get(name)) for name in read_fields})
        records.append(
            PreviewRecord(
                id=sample.id,
                identifier=None,
                title=sample.title,
                url=sample.url,
                created_at=created_at if isinstance(created_at, datetime) else None,
                passes=passes,
                malformed=False,
                fields=values,
                failed_conditions=None,
                failed_properties=None if passes else tuple(index for index, ok in enumerate(met) if not ok),
            )
        )
    return SourceFilterPreview(
        status=SourceFilterPreviewStatus.OK,
        error=None,
        catalog_version=None,
        lookback_days=PREVIEW_LOOKBACK_DAYS,
        total_count=int(total),
        passing_count=int(passing),
        passing=tuple(record for record in records if record.passes),
        excluded=tuple(record for record in records if not record.passes),
    )


def _filters_outcome(status: SourceFilterPreviewStatus, error: str | None = None) -> SourceFilterPreview:
    return SourceFilterPreview(status=status, error=error, catalog_version=None, lookback_days=PREVIEW_LOOKBACK_DAYS)


def _invalid_filters(error: FilterValidationError) -> SourceFilterPreview:
    return replace(
        _filters_outcome(SourceFilterPreviewStatus.INVALID_EXPRESSION, str(error)),
        error_code=error.code,
        error_start=error.start,
        error_end=error.end,
    )


def _failed_table_preview(error: Exception, team: Team, source_product: str, source_type: str) -> SourceFilterPreview:
    """The preview that says why a table could not be read."""
    if isinstance(error, TableAccessDeniedError):
        return _filters_outcome(SourceFilterPreviewStatus.ACCESS_DENIED)
    if isinstance(error, FilterValidationError):
        if error.code in _TABLE_ERROR_CODES:
            return _filters_outcome(SourceFilterPreviewStatus.INCOMPATIBLE_TABLE, str(error))
        return _invalid_filters(error)
    return _filters_outcome(
        SourceFilterPreviewStatus.QUERY_FAILED, _query_failure(error, team, source_product, source_type)
    )


def preview_source_filters(
    *,
    team: Team,
    user: User,
    source_product: str,
    source_type: str,
    filters: object,
    scope_ids: list[str] | None = None,
) -> SourceFilterPreview:
    """Evaluate unsaved property filters against the records emission would read over the lookback window.

    `scope_ids` replaces the source's saved allowlist when it is not None. Pass validated, stripped ids.

    Raises `FilterValidationError("not_available")` when the source takes no filters.
    The query runs as `user`, under warehouse access control, unlike emission, which reads as the system.
    """
    if not filterable_configs(source_product, source_type) or not source_filters_flag_enabled(
        str(team.organization_id)
    ):
        raise FilterValidationError("not_available", "Filters are not available for this source.")
    try:
        saved = SavedSourceFilters.from_config(filters)
    except FilterValidationError as error:
        return _invalid_filters(error)
    inputs = _preview_inputs(team, user, source_product, source_type)
    if isinstance(inputs, SourceFilterPreviewStatus):
        return _filters_outcome(inputs)
    previews: list[SourceFilterPreview] = []
    for table in inputs.tables:
        try:
            previews.append(
                _preview_table_filters(team, user, inputs.database, table, saved, inputs.source_config, scope_ids)
            )
        except Exception as error:
            return _failed_table_preview(error, team, source_product, source_type)
    return _combine(None, previews)
