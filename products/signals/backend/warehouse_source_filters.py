"""Check a warehouse source's property filters against the tables its records come from, before they are saved."""

from uuid import UUID

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import BaseHogQLError, ExposedHogQLError, ResolutionError, TableAccessDeniedError
from posthog.hogql.printer.utils import prepare_and_print_ast

from posthog.dataclasses import frozen
from posthog.models import Team, User

from products.signals.backend.emission.fetchers.data_warehouse import FILTER_SOURCE_ALIAS, applies_filters_in_query
from products.signals.backend.emission.registry import (
    SignalSourceTableConfig,
    get_signal_config,
    signal_configs_for,
    warehouse_source_types_for,
)
from products.signals.backend.filter_expression import FilterValidationError
from products.signals.backend.source_filter_guard import (
    BoundSourceFilters,
    SavedSourceFilters,
    SourceFilterFields,
    bind_source_filters,
    emitter_fields,
    physical_columns,
)
from products.signals.backend.source_filters import SourceFilterValidation, source_filters_flag_enabled
from products.warehouse_sources.backend.facade import api as warehouse_sources


@frozen
class EmittingSchema:
    table_id: UUID | None
    config: SignalSourceTableConfig


@frozen
class EmittingTable:
    name: str
    config: SignalSourceTableConfig


def emitting_schemas(team_id: int, source_product: str, source_type: str) -> list[EmittingSchema]:
    """The team's syncing schemas whose rows become this source's signals, each with its emission config."""
    warehouse_source_types = warehouse_source_types_for(source_product, source_type)
    matched: list[EmittingSchema] = []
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
                matched.append(EmittingSchema(table_id=schema.table_id, config=config))
    return matched


def emitting_tables(team_id: int, schemas: list[EmittingSchema]) -> list[EmittingTable]:
    """The queryable table of each schema that has synced at least once."""
    table_keys = warehouse_sources.all_queryable_table_keys(team_id)
    return [
        EmittingTable(name=table_keys[schema.table_id].queryable_key, config=schema.config)
        for schema in schemas
        if schema.table_id is not None and schema.table_id in table_keys
    ]


def filterable_configs(source_product: str, source_type: str) -> list[SignalSourceTableConfig]:
    """The source's emission configs, or none when it cannot apply saved filters.

    One identity can cover several tables. A filter must hold for all of them, so the source takes
    filters only when every fetcher behind it applies them in its query.
    """
    configs = signal_configs_for(source_product, source_type)
    return configs if configs and all(applies_filters_in_query(config) for config in configs) else []


def _bind(
    saved: SavedSourceFilters, config: SignalSourceTableConfig, *, columns: frozenset[str], team: Team
) -> BoundSourceFilters:
    return bind_source_filters(
        saved,
        SourceFilterFields(emitter_fields=emitter_fields(config.fields), columns=columns),
        team=team,
        source_alias=FILTER_SOURCE_ALIAS,
    )


def _check_resolves(bound: BoundSourceFilters, table_name: str, *, team: Team, database: Database) -> None:
    """Resolve the bound filter against the table, without running it."""
    query = ast.SelectQuery(
        select=[ast.Constant(value=1)],
        select_from=ast.JoinExpr(table=ast.Field(chain=[*table_name.split(".")]), alias=FILTER_SOURCE_ALIAS),
        where=bound.matches,
    )
    try:
        prepare_and_print_ast(
            query, HogQLContext(team_id=team.pk, database=database, enable_select_queries=True), "clickhouse"
        )
    except TableAccessDeniedError:
        raise
    except BaseHogQLError as error:
        # Other errors can describe PostHog's own query internals, so only these two reach the caller as written.
        readable = isinstance(error, ExposedHogQLError | ResolutionError)
        raise FilterValidationError(
            "unresolved", str(error) if readable else "The filter cannot be applied to this table."
        ) from error


def validate_source_filters(
    *, team: Team, user: User | None, source_product: str, source_type: str, raw: object
) -> SavedSourceFilters:
    """Check filters a client wants to save, and return them in the stored form.

    Raises `FilterValidationError` when the source takes no filters, a property is not allowed, or a
    synced table cannot answer it. `user` decides which tables can be read, like the preview does.
    """
    configs = filterable_configs(source_product, source_type)
    if not configs or not source_filters_flag_enabled(str(team.organization_id)):
        raise FilterValidationError("not_available", "Filters are not available for this source.")
    saved = SavedSourceFilters.from_config(raw)
    tables = emitting_tables(team.pk, emitting_schemas(team.pk, source_product, source_type))
    if not tables:
        # Nothing has synced, so there are no columns to check against. The names every emitter of the
        # source reads are known from code, and a filter that uses only those is safe to save.
        for config in configs:
            _bind(saved, config, columns=frozenset(), team=team)
        return saved
    database = Database.create_for(team=team, user=user)
    for table in tables:
        try:
            table_fields = database.get_table(table.name).fields
            bound = _bind(saved, table.config, columns=physical_columns(table_fields), team=team)
            _check_resolves(bound, table.name, team=team, database=database)
        except TableAccessDeniedError as error:
            raise FilterValidationError(
                "access_denied", f"You need access to the table {table.name} to filter this source."
            ) from error
        except FilterValidationError as error:
            reason = str(error).rstrip(".")
            located = FilterValidationError(error.code, f"{reason}. Checked against the table {table.name}.")
            located.start, located.end = error.start, error.end
            raise located from error
    return saved


def check_source_filters(
    *, team: Team, user: User | None, source_product: str, source_type: str, raw: object
) -> SourceFilterValidation:
    """Whether filters could be saved, and why not, without saving them.

    Raises `FilterValidationError("not_available")` when the source takes no filters.
    """
    try:
        validate_source_filters(team=team, user=user, source_product=source_product, source_type=source_type, raw=raw)
    except FilterValidationError as error:
        if error.code == "not_available":
            raise
        return SourceFilterValidation(
            catalog_version=None,
            error=str(error),
            error_code=error.code,
            error_start=error.start,
            error_end=error.end,
        )
    return SourceFilterValidation(catalog_version=None)
