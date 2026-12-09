from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, cast

from posthog.schema_enums import InCohortVia, PropertyGroupsMode

if TYPE_CHECKING:
    from posthog.schema import HogQLQueryModifiers

    from posthog.models.team import Team
    from posthog.models.user import User

    from products.authorization.backend.facade.contracts import ObjectIds

from posthog.hogql import ast
from posthog.hogql.base import _T_AST
from posthog.hogql.compilation import bounded_compilation
from posthog.hogql.constants import SQL_TARGET_DIALECTS, HogQLDialect, HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import InternalHogQLError
from posthog.hogql.modifiers import create_default_modifiers_for_team, set_default_in_cohort_via
from posthog.hogql.observability import (
    collect_hogql_sql_shape,
    collect_hogql_type_coverage,
    create_hogql_type_observability,
    emit_hogql_type_observability,
)
from posthog.hogql.printer.base import BasePrinter
from posthog.hogql.printer.clickhouse import ClickHousePrinter
from posthog.hogql.printer.duckdb import DuckDBPrinter
from posthog.hogql.printer.hogql import HogQLPrinter
from posthog.hogql.printer.mysql import MySQLPrinter
from posthog.hogql.printer.postgres import PostgresPrinter
from posthog.hogql.printer.redshift import RedshiftPrinter
from posthog.hogql.printer.snowflake import SnowflakePrinter
from posthog.hogql.resolver import ResolverFactory, resolve_types, swapping_flag_calls_in_views
from posthog.hogql.transforms.bot_classification_out_of_prewhere import keep_bot_classification_out_of_prewhere
from posthog.hogql.transforms.cross_join import DirectEqualities, optimize_cross_joins
from posthog.hogql.transforms.events_predicate_pushdown import apply_events_predicate_pushdown, events_pushdown_enabled
from posthog.hogql.transforms.events_read_in_order import order_events_reads_by_sort_key
from posthog.hogql.transforms.fast_property_filters_first import put_fast_property_filters_first
from posthog.hogql.transforms.flag_calls_from_flag_evaluations import resolve_flag_calls_from_flag_evaluations
from posthog.hogql.transforms.ignore_unread_column_skip_indexes import ignore_unread_column_skip_indexes
from posthog.hogql.transforms.in_cohort import resolve_in_cohorts, resolve_in_cohorts_conjoined
from posthog.hogql.transforms.json_property_pushdown import (
    has_rewritable_json_extract,
    rewrite_json_extract_to_property,
)
from posthog.hogql.transforms.lazy_tables import resolve_lazy_tables, take_join_filters
from posthog.hogql.transforms.logical_property_lowering import lower_property_access
from posthog.hogql.transforms.materialized_ctes import materialize_repeated_ctes
from posthog.hogql.transforms.metrics_time_bucket_bounds import add_metrics_time_bucket_bounds
from posthog.hogql.transforms.negated_person_filters import rewrite_negated_person_filters
from posthog.hogql.transforms.projection_pushdown import pushdown_projections
from posthog.hogql.transforms.property_types import PropertySwapper, build_property_swapper
from posthog.hogql.transforms.type_aware_simplification import (
    simplify_argmax_over_non_nullable,
    simplify_redundant_type_operations,
)
from posthog.hogql.visitor import clone_expr
from posthog.hogql.workload import WorkloadCollector

from posthog.clickhouse.workload import PINNED_CLUSTER_WORKLOADS, Workload
from posthog.week_start_day import WeekStartDay

PRINTER_CLASSES: dict[HogQLDialect, type[BasePrinter]] = {
    "clickhouse": ClickHousePrinter,
    "postgres": PostgresPrinter,
    "duckdb": DuckDBPrinter,
    "mysql": MySQLPrinter,
    "snowflake": SnowflakePrinter,
    "redshift": RedshiftPrinter,
    "hogql": HogQLPrinter,
}


def to_printed_hogql(
    query: ast.Expr,
    team: "Team",
    modifiers: "HogQLQueryModifiers | None" = None,
    *,
    bypass_warehouse_access_control: bool = False,
    database: Database | None = None,
    user: "User | None" = None,
    readable_cohorts: "ObjectIds | None" = None,
) -> str:
    """Prints the HogQL query without mutating the node.

    Pass `user` so that cohort names resolve among the cohorts that user may read, as they do in the executed query.
    Pass `readable_cohorts` when the caller has already listed them, so the printer does not list them again.

    Pass `database` to reuse an already-built schema instead of building a new one — building the
    full database is the dominant cost of printing on teams with many warehouse tables.
    """
    return prepare_and_print_ast(
        clone_expr(query),
        dialect="hogql",
        context=HogQLContext(
            team_id=team.pk,
            enable_select_queries=True,
            modifiers=create_default_modifiers_for_team(team, modifiers),
            bypass_warehouse_access_control=bypass_warehouse_access_control,
            database=database,
            user=user,
            readable_cohorts=readable_cohorts,
        ),
        pretty=True,
    )[0]


@bounded_compilation
def prepare_and_print_ast(
    node: _T_AST,
    context: HogQLContext,
    dialect: HogQLDialect,
    stack: list[ast.SelectQuery] | None = None,
    settings: HogQLGlobalSettings | None = None,
    pretty: bool = False,
    prepared_ast_transform: Callable[[_T_AST], _T_AST] | None = None,
) -> tuple[str, _T_AST | None]:
    previous_type_observability = context.type_observability
    context.type_observability = create_hogql_type_observability(
        dialect=dialect,
        source=context.observability_source,
    )
    try:
        prepared_ast = prepare_ast_for_printing(
            node=node,
            context=context,
            dialect=dialect,
            stack=stack,
            settings=settings,
            _finalize_trino=dialect != "trino",
        )
        if prepared_ast is None:
            if context.type_observability is not None:
                context.type_observability.result = "empty"
            return "", None
        if prepared_ast_transform is not None:
            prepared_ast = prepared_ast_transform(prepared_ast)

        if dialect == "trino":
            from posthog.hogql.transforms.trino.transpiler import (  # noqa: PLC0415 -- load the optional backend only for Trino compilation
                TrinoTranspilerInput,
                transpile_prepared_hogql_to_trino,
            )

            database = context.database
            with context.timings.measure("trino_transpiler"):
                transpiled = transpile_prepared_hogql_to_trino(
                    TrinoTranspilerInput(
                        node=prepared_ast,
                        values=tuple(context.values.items()),
                        table_locators=context.trino_table_locators,
                        persons_on_events_mode=context.modifiers.personsOnEventsMode,
                        convert_to_project_timezone=context.modifiers.convertToProjectTimezone,
                        limit_top_select=context.limit_top_select,
                        limit_context=context.limit_context,
                        timezone=database.get_timezone() if database is not None else context.timezone or "UTC",
                        week_start_day=(
                            database.get_week_start_day()
                            if database is not None
                            else context.week_start_day or WeekStartDay.SUNDAY
                        ),
                        within_non_hogql_query=context.within_non_hogql_query,
                        stack=tuple(stack or []),
                        settings=settings,
                        pretty=pretty,
                    )
                )
            context.values.clear()
            context.values.update(transpiled.values)
            prepared_ast = cast(_T_AST, transpiled.node)
            printed = transpiled.sql
            collect_hogql_type_coverage(transpiled.prepared_node, context.type_observability, context)
            collect_hogql_sql_shape(transpiled.prepared_node, context.type_observability)
        else:
            collect_hogql_type_coverage(prepared_ast, context.type_observability, context)
            collect_hogql_sql_shape(prepared_ast, context.type_observability)
            printed = print_prepared_ast(
                node=prepared_ast,
                context=context,
                dialect=dialect,
                stack=stack,
                settings=settings,
                pretty=pretty,
            )

        return printed, prepared_ast
    except Exception:
        if context.type_observability is not None:
            context.type_observability.result = "error"
            context.type_observability.record_unknown("inference_exception")
        raise
    finally:
        emit_hogql_type_observability(context.type_observability)
        context.type_observability = previous_type_observability


@bounded_compilation
def prepare_ast_for_printing(
    node: _T_AST,  # node is mutated
    context: HogQLContext,
    dialect: HogQLDialect,
    stack: list[ast.SelectQuery] | None = None,
    settings: HogQLGlobalSettings | None = None,
    resolver_factory: ResolverFactory | None = None,
    *,
    _finalize_trino: bool = True,
) -> _T_AST | None:
    if context.database is None:
        with context.timings.measure("create_hogql_database"):  # Legacy name to keep backwards compatibility
            # Passing both `team_id` and `team` because `team` is not always available in the context
            context.database = Database.create_for(
                context.team_id,
                modifiers=context.modifiers,
                team=context.team,
                user=context.user,
                timings=context.timings,
                bypass_warehouse_access_control=context.bypass_warehouse_access_control,
                use_cached_sources=context.use_cached_sources,
                trigger="printer",
            )
    if context.direct_postgres_connection_metadata is None and context.database is not None:
        context.direct_postgres_connection_metadata = getattr(context.database, "_direct_connection_metadata", None)

    context.modifiers = set_default_in_cohort_via(context.modifiers)
    if dialect == "clickhouse":
        # The resolver inlines a saved view's body during type resolution and lazy-table resolution, after the swap of
        # the top-level query runs.
        resolver_factory = swapping_flag_calls_in_views(resolver_factory)

    if dialect == "trino":
        from posthog.hogql.transforms.trino.normalize import (  # noqa: PLC0415 -- load the optional backend only for Trino compilation
            normalize_trino_ast,
        )
        from posthog.hogql.transforms.trino.timestamp_ranges import (  # noqa: PLC0415 -- load the optional backend only for Trino compilation
            add_events_timestamp_ranges,
        )
        from posthog.hogql.transforms.trino.validate import (  # noqa: PLC0415 — breaks validator → printer package cycle
            validate_trino_context,
            validate_trino_source_ast,
        )

        with context.timings.measure("validate_trino_context"):
            validate_trino_context(context)
        with context.timings.measure("validate_trino_source_ast"):
            validate_trino_source_ast(node)

    # Load restrictions before type resolution because ClickHouse removes restricted fields while resolving properties.
    # Trino rejects the entire compilation because partial masking could miss indirect reads through expanded queries.
    # Postgres and DuckDB compile external warehouse sources, which do not contain restrictable event/person properties.
    if context.team_id is not None and context.restricted_properties is None:
        # Deferred: a Django-side load at the prepare boundary (same seam as Database.create_for and
        # load_property_metadata) — keeping it behind the call is what lets the printer package import
        # without django.setup().
        from products.access_control.backend.property_access_control import (  # noqa: PLC0415
            get_restricted_properties_with_group_type_index_for_team,
        )

        with context.timings.measure("load_restricted_properties"):
            if context.team is not None and context.team.pk == context.team_id:
                context.restricted_properties = get_restricted_properties_with_group_type_index_for_team(
                    user=context.user, team=context.team
                )
            else:
                context.restricted_properties = get_restricted_properties_with_group_type_index_for_team(
                    user=context.user, team_id=context.team_id
                )

    if dialect == "trino" and context.restricted_properties:
        from posthog.hogql.transforms.trino.errors import (  # noqa: PLC0415 -- load the optional backend only for Trino compilation
            TrinoLoweringError,
        )

        raise TrinoLoweringError(
            "TRINO_RESTRICTED_PROPERTIES_UNSUPPORTED",
            "property-level access control",
            node if isinstance(node, ast.Expr) else None,
            detail="Trino compilation is unavailable when property-level access restrictions apply.",
        )

    if context.modifiers.inCohortVia == InCohortVia.LEFTJOIN_CONJOINED:
        with context.timings.measure("resolve_in_cohorts_conjoined"):
            resolve_in_cohorts_conjoined(node, dialect, context, stack, resolver_factory=resolver_factory)

    # Logical person_id fields expand into corrected-identity expressions during resolution.
    direct_equalities = DirectEqualities()
    if dialect == "clickhouse" and context.modifiers.optimizeCrossJoins:
        direct_equalities.visit(node)

    with context.timings.measure("resolve_types"):
        resolve = partial(
            resolve_types,
            context=context,
            dialect=dialect,
            scopes=[scope.type for scope in stack if scope.type is not None] if stack else None,
            resolver_factory=resolver_factory,
        )
        if dialect == "clickhouse":
            node = resolve_flag_calls_from_flag_evaluations(node, context, resolve)
        else:
            node = resolve(node)

    # Project constant-key JSONExtractString on argMax lazy tables (groups/persons) into the
    # aggregate, so it does not materialize the whole JSON blob per row. Rewrites the call to a
    # property access and re-resolves, so the resolver assigns types rather than us building them.
    # Must run after type resolution and before lazy-table resolution.
    if dialect == "clickhouse" and has_rewritable_json_extract(node, context):
        with context.timings.measure("rewrite_json_extract_to_property"):
            node = rewrite_json_extract_to_property(node, context)
        with context.timings.measure("resolve_types_after_json_pushdown"):
            node = resolve_types(
                node,
                context,
                dialect=dialect,
                scopes=[scope.type for scope in stack if scope.type is not None] if stack else None,
                resolver_factory=resolver_factory,
            )

    # This rewrite needs resolved types to find the persons-join fields. It must run before lazy-table resolution, so
    # that lazy-table resolution never adds the persons join when the rewrite removes every field that reads it.
    if dialect == "clickhouse" and context.modifiers.negatedPersonFiltersNotIn:
        with context.timings.measure("rewrite_negated_person_filters"):
            rewritten = rewrite_negated_person_filters(node, context)
        if rewritten is not None:
            with context.timings.measure("resolve_types_after_negated_person_filters"):
                node = resolve_types(
                    rewritten,
                    context,
                    dialect=dialect,
                    scopes=[scope.type for scope in stack if scope.type is not None] if stack else None,
                    resolver_factory=resolver_factory,
                )

    # Modifier drives the production rollout (per-team override / staged default); the context flag
    # remains as the direct opt-in for tests and internal callers.
    if context.enable_type_aware_cast_simplification or context.modifiers.typeAwareCastSimplification:
        with context.timings.measure("type_aware_cast_simplification"):
            node = simplify_redundant_type_operations(node, context, dialect)

    # Detect workload from resolved table types and store on context
    with context.timings.measure("workload_detection"):
        collector = WorkloadCollector(default_workload=Workload.DEFAULT)
        collector.visit(node)
        context.workload = collector.get_workload()

    # Logs, spans and metrics tables split attributes across typed `*_map_str/_float/_datetime` Map columns.
    # A type-suffixed attribute key (e.g. `host__str`) only resolves to its physical column via property groups, which
    # are active under OPTIMIZED. Without OPTIMIZED the read falls back to a subscript on the un-suffixed `attributes`
    # alias, where the suffixed key never matches — so `is not` filters match every row and `equals` filters match none
    # (silently wrong, not an error). OPTIMIZED is therefore required for correctness here, not merely a perf mode, so
    # force it for every logs or metrics query regardless of any non-OPTIMIZED value a caller may have set — after workload
    # detection, before property resolution reads the modifier.
    if (
        context.workload in PINNED_CLUSTER_WORKLOADS
        and context.modifiers.propertyGroupsMode != PropertyGroupsMode.OPTIMIZED
    ):
        context.modifiers.propertyGroupsMode = PropertyGroupsMode.OPTIMIZED

    if dialect == "clickhouse" and context.modifiers.optimizeCrossJoins:
        with context.timings.measure("optimize_cross_joins"):
            optimize_cross_joins(node, context, direct_equalities)

    if context.modifiers.optimizeProjections:
        from posthog.models.instance_setting import (  # noqa: PLC0415 -- keeps the printer importable without Django
            get_instance_setting,
        )

        if get_instance_setting("HOGQL_PROJECTION_OPTIMIZATION_ENABLED"):
            narrow_properties = dialect == "clickhouse" and get_instance_setting("HOGQL_PROPERTIES_NARROWING_ENABLED")
            with context.timings.measure("projection_pushdown"):
                node = pushdown_projections(node, context, narrow_properties=narrow_properties)
            # Pushdown mutates SelectQueryType.columns, staling cached CTE tables. Drop them so a
            # wrongly pruned column fails loudly at compile time instead of emitting broken SQL.
            context.cte_database_table_cache.clear()

    if dialect == "clickhouse" and context.modifiers.materializeRepeatedCTEs:
        from django.conf import (
            settings as django_settings,  # noqa: PLC0415 -- deployment capability is read only on opt-in compilation
        )

        if django_settings.HOGQL_MATERIALIZED_CTE_SUPPORTED and (
            settings is None or settings.enable_analyzer is not False
        ):
            with context.timings.measure("materialize_repeated_ctes"):
                materialize_repeated_ctes(node, context)

    if dialect == "trino":
        with context.timings.measure("trino_structural_lowering"):
            # The next resolver pass looks up logical schema keys, which may differ from physical column names.
            node = cast(_T_AST, normalize_trino_ast(node, context, physical_names=False))
            node = cast(_T_AST, add_events_timestamp_ranges(node, context))
        with context.timings.measure("resolve_types_after_trino_structural_lowering"):
            node = clone_expr(node, clear_types=True)
            node = resolve_types(
                node,
                context,
                dialect=dialect,
                scopes=[scope.type for scope in stack if scope.type is not None] if stack else None,
                resolver_factory=resolver_factory,
            )

    # Other dialects take the filters at the entry of `resolve_lazy_tables`. ClickHouse runs the property swapper first.
    if dialect == "clickhouse":
        take_join_filters(node, context)

    if dialect in SQL_TARGET_DIALECTS:
        with context.timings.measure("resolve_lazy_tables"):
            resolve_lazy_tables(node, dialect, stack, context, resolver_factory=resolver_factory)

        # Lower JSON-blob property reads to dialect-neutral PropertyAccess nodes. The warehouse dialects have no
        # materialized columns, so logical lowering is the whole story for them (no ClickHouse property resolution).
        with context.timings.measure("lower_property_access"):
            node = lower_property_access(node, context, follow_subquery_columns=dialect == "trino")

    if dialect == "clickhouse":
        with context.timings.measure("resolve_property_types"):
            build_property_swapper(node, context)
            if context.property_swapper is None:
                return None

            # It would be nice to be able to run property swapping after we resolve lazy tables, so that logic added onto the lazy tables
            # could pass through the swapper. However, in the PropertySwapper, the group_properties and the S3 Table join
            # rely on the existence of lazy tables in the AST. They must be run before we resolve lazy tables. Because groups are
            # not currently used in any sort of where clause optimization (WhereClauseExtractor or PersonsTable), this is okay.
            # We also have to call the group property swapper manually in `lazy_tables.py` after we do a join
            node = PropertySwapper(
                timezone=context.property_swapper.timezone,
                group_properties=context.property_swapper.group_properties,
                event_properties=context.property_swapper.event_properties,
                person_properties=context.property_swapper.person_properties,
                context=context,
                setTimeZones=False,
                before_lazy_tables=True,
            ).visit(node)

        with context.timings.measure("resolve_lazy_tables"):
            resolve_lazy_tables(node, dialect, stack, context, resolver_factory=resolver_factory)

        # Sibling aggregating LEFT JOINs over federated Postgres tables execute their scans
        # sequentially; merging them into one UNION ALL join overlaps the per-scan latency.
        if context.modifiers is not None and context.modifiers.mergeFederatedAggregateJoins:
            with context.timings.measure("merge_federated_aggregate_joins"):
                # Deferred: same module-level cycle as clickhouse_property_resolution below.
                from posthog.hogql.transforms.federated_join_merge import (
                    merge_federated_aggregate_joins,  # noqa: PLC0415
                )

                node = merge_federated_aggregate_joins(node, context, dialect, stack, resolver_factory=resolver_factory)

        with context.timings.measure("swap_properties"):
            node = PropertySwapper(
                timezone=context.property_swapper.timezone,
                group_properties={},
                person_properties=context.property_swapper.person_properties,
                event_properties=context.property_swapper.event_properties,
                context=context,
                setTimeZones=context.modifiers.convertToProjectTimezone is not False,
            ).visit(node)

        # The two passes that replaced the printer's old property handling, in order. Both run AFTER the PropertySwapper
        # passes, so any scalar cast already wraps the property. (1) Lowering replaces every blob `PropertyType` Field with
        # a `PropertyAccess` — a plain "read these keys from this blob", no decision about how. (2) Property resolution
        # then picks the source: each `PropertyAccess` backed by a materialized / skip-index / property-group column is
        # rewritten to read that column; the rest survive and print as the raw JSON extract. The within_non_hogql_query
        # (lightweight-DELETE) path runs through here too; the printer renders every column bare there (the single-table
        # mutation analyzer rejects table prefixes), so no extra marking is needed.
        with context.timings.measure("lower_property_access"):
            node = lower_property_access(node, context)

        # Cohort-gated events data retention: floor every events scan to now() - retention. Computed once here
        # (the per-scan printer hook can't afford the team lookup + flag eval); the printer reads it off the context.
        # Gated on the backend-only apply_events_retention_floor flag so server-side paths that must bypass the floor
        # — e.g. the GDPR data-deletion mutation path — can opt out; the flag can't be set from a query, so the
        # enforcement floor still can't be circumvented by a query-supplied modifier.
        with context.timings.measure("events_retention_floor"):
            if context.apply_events_retention_floor:
                # Deferred: Django-side load at the prepare boundary; see the restricted-properties load above.
                from posthog.models.team.event_retention import events_retention_months_for_team  # noqa: PLC0415

                context.events_retention_months = events_retention_months_for_team(context.team, context.team_id)

        # Events predicate pushdown runs on the lowered AST (between lowering and property resolution), so it matches the
        # dialect-neutral PropertyAccess form. Its pre-filtering subquery projects only source columns (raw blobs and
        # bare events columns); outer blob references are re-typed onto the subquery, so the resolution pass substitutes
        # physical columns only inside the subquery body — where the real events table is in scope — and outer
        # references print as JSON extracts over the projected blob.
        if events_pushdown_enabled(context.modifiers):
            with context.timings.measure("events_predicate_pushdown"):
                node = apply_events_predicate_pushdown(node, context)

        if context.uses_new_events_schema():
            # Before property resolution, while a property read is still a PropertyAccess that carries its key path.
            with context.timings.measure("fast_property_filters_first"):
                node = put_fast_property_filters_first(node, context)

        # Before property resolution, while a property read is still a PropertyAccess that carries its key path.
        with context.timings.measure("bot_classification_out_of_prewhere"):
            node = keep_bot_classification_out_of_prewhere(node, context)

        with context.timings.measure("clickhouse_property_resolution"):
            # Deferred to break the module-level cycle cpr → printer.base → printer package init →
            # utils → cpr, so clickhouse_property_resolution imports standalone in a bare
            # interpreter (guarded by test_no_django_imports).
            from posthog.hogql.transforms.clickhouse_property_resolution import (  # noqa: PLC0415
                clickhouse_property_resolution,
            )

            node = clickhouse_property_resolution(node, context, settings)

        with context.timings.measure("ignore_unread_column_skip_indexes"):
            ignore_unread_column_skip_indexes(node, context)

        if context.order_events_reads_by_sort_key:
            # After property resolution, so the timestamp column is already wrapped and every table type is final.
            with context.timings.measure("events_read_in_order"):
                node = order_events_reads_by_sort_key(node)

        # After property resolution, so the timestamp column is already wrapped and every table type is final.
        with context.timings.measure("metrics_time_bucket_bounds"):
            node = add_metrics_time_bucket_bounds(node)

        # We support global query settings, and local subquery settings.
        # If the global query is a select query with settings, merge the two.
        if isinstance(node, ast.SelectQuery) and node.settings is not None and settings is not None:
            for key, value in node.settings.model_dump().items():
                if value is not None:
                    settings.__setattr__(key, value)
            node.settings = None

    if context.modifiers.inCohortVia == InCohortVia.LEFTJOIN:
        with context.timings.measure("resolve_in_cohorts"):
            resolve_in_cohorts(node, dialect, stack, context, resolver_factory=resolver_factory)

    if dialect == "trino" and _finalize_trino:
        from posthog.hogql.transforms.trino.validate import (  # noqa: PLC0415 — breaks validator → printer package cycle
            validate_trino_ready_ast,
        )

        with context.timings.measure("finalize_trino_lowering"):
            node = cast(_T_AST, normalize_trino_ast(node, context))
        with context.timings.measure("finalize_trino_property_access"):
            node = lower_property_access(node, context)
        with context.timings.measure("validate_trino_ready_ast"):
            validate_trino_ready_ast(node, context)

    # Drop argmax_select's tuple()/tupleElement() wrap for non-nullable columns; runs last so resolved nullability is final. ClickHouse-only.
    if dialect == "clickhouse":
        with context.timings.measure("simplify_argmax_over_non_nullable"):
            node = simplify_argmax_over_non_nullable(node, context)

    # We add a team_id guard right before printing. It's not a separate step here.
    return node


@bounded_compilation
def print_prepared_ast(
    node: _T_AST,
    context: HogQLContext,
    dialect: HogQLDialect,
    stack: list[ast.SelectQuery] | None = None,
    settings: HogQLGlobalSettings | None = None,
    pretty: bool = False,
) -> str:
    with context.timings.measure("printer"):
        printer_stack = cast(list[ast.AST], stack or [])

        if dialect == "trino":
            from posthog.hogql.printer.trino import (  # noqa: PLC0415 -- other dialects do not need the Trino backend
                TrinoPrinter,
            )

            printer_class: type[BasePrinter] | None = TrinoPrinter
        else:
            printer_class = PRINTER_CLASSES.get(dialect)
        if printer_class is None:
            raise InternalHogQLError(f"Invalid SQL dialect: {dialect}")

        printer = printer_class(
            context=context,
            stack=printer_stack,
            settings=settings,
            pretty=pretty,
        )

        return printer.visit(node)
