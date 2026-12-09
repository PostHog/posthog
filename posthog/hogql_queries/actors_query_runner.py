import itertools
from collections.abc import Iterable, Iterator, Sequence
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Optional, cast

if TYPE_CHECKING:
    from posthog.event_usage import AnalyticsProps

    from products.customer_analytics.backend.facade.queries import AccountUsersQueryRunner

from posthoganalytics import feature_enabled

from posthog.schema import (
    ActorsQuery,
    ActorsQueryResponse,
    CachedActorsQueryResponse,
    DashboardFilter,
    InsightActorsQuery,
    TrendsQuery,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLQuerySettings, LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_expr, parse_order_expr
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.property import has_aggregation
from posthog.hogql.resolver_utils import extract_select_queries
from posthog.hogql.visitor import clone_expr

from posthog.api.person import PERSON_DEFAULT_DISPLAY_NAME_PROPERTIES
from posthog.clickhouse.query_tagging import tag_contains_user_hogql
from posthog.hogql_queries.actor_strategies import ActorStrategy, GroupStrategy, PersonStrategy, SessionStrategy
from posthog.hogql_queries.insight_actors_query_runner import InsightActorsQueryRunner
from posthog.hogql_queries.paginators import HogQLHasMorePaginator
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner, ExecutionMode, QueryRunner, get_query_runner
from posthog.hogql_queries.utils.person_display_name import person_display_name_property_exprs
from posthog.models import User
from posthog.slo.context import tag_current_slo

from products.product_analytics.backend.facade.queries import FunnelsQueryRunner


class ActorsQueryRunner(AnalyticsQueryRunner[ActorsQueryResponse]):
    query: ActorsQuery
    cached_response: CachedActorsQueryResponse

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.paginator = HogQLHasMorePaginator.from_limit_context(
            limit_context=self.limit_context, limit=self.query.limit, offset=self.query.offset
        )
        self.source_query_runner: Optional[QueryRunner] = None

        if self.query.source:
            self.source_query_runner = get_query_runner(
                self.query.source, self.team, self.timings, self.limit_context, self.modifiers, user=self.user
            )
            self.modifiers = self.source_query_runner.modifiers
        else:
            # For direct person queries (no source), ensure we use V2 to get latest person data only
            # This fixes the issue where deleted person properties still show up from old person rows
            from posthog.schema import PersonsArgMaxVersion

            if (
                self.modifiers.personsArgMaxVersion is None
                or self.modifiers.personsArgMaxVersion == PersonsArgMaxVersion.AUTO
            ):
                self.modifiers = self.modifiers.model_copy()
                self.modifiers.personsArgMaxVersion = PersonsArgMaxVersion.V2

        self.strategy = self.determine_strategy()
        self.calculating = False

    def _child_runners(self) -> Iterable[QueryRunner]:
        return [self.source_query_runner] if self.source_query_runner is not None else []

    def _get_account_users_source(self) -> "AccountUsersQueryRunner | None":
        if self.query.source is not None and self.query.source.kind == "AccountUsersQuery":
            return cast("AccountUsersQueryRunner", self.source_query_runner)
        return None

    @property
    def shared_database(self) -> Database:
        source = self._get_account_users_source()
        if source is None:
            return super().shared_database
        return source.get_catalog_database(lambda: super(ActorsQueryRunner, self).shared_database)

    def build_hogql_context(self, **kwargs: object) -> HogQLContext:
        context = super().build_hogql_context(**kwargs)
        source = self._get_account_users_source()
        return source.get_actors_hogql_context(context) if source is not None else context

    def _on_user_changed(self) -> None:
        super()._on_user_changed()
        self.strategy = self.determine_strategy()

    def run(
        self,
        execution_mode: ExecutionMode = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
        user: Optional[User] = None,
        query_id: Optional[str] = None,
        insight_id: Optional[int] = None,
        dashboard_id: Optional[int] = None,
        cache_age_seconds: Optional[int] = None,
        analytics_props: Optional["AnalyticsProps"] = None,
    ):
        # This runner takes the run() user verbatim, including None. A bare assignment would
        # hide the change from the base run(), leaving the shared database and access-control
        # snapshot scoped to the previous user.
        self.set_user(user)
        account_users_source = self._get_account_users_source()
        if account_users_source is not None:
            account_users_source.validate_execution_mode(execution_mode)
            self._shared_database = None
        with (
            account_users_source.catalog_context(
                self.query, track_catalog=execution_mode != ExecutionMode.CACHE_ONLY_NEVER_CALCULATE
            )
            if account_users_source is not None
            else nullcontext()
        ):
            response = super().run(
                execution_mode,
                user,
                query_id,
                insight_id,
                dashboard_id,
                cache_age_seconds,
                analytics_props=analytics_props,
            )
            if account_users_source is not None:
                account_users_source.set_catalog_result(response)
            return response

    def validate_query_runner_access(self, user: User) -> bool:
        if self.source_query_runner is not None:
            self.source_query_runner.validate_query_runner_access(user)
        return super().validate_query_runner_access(user)

    def get_cache_key_variant(self) -> str:
        source_variant = self.source_query_runner.get_cache_key_variant() if self.source_query_runner else ""
        return super().get_cache_key_variant() + source_variant

    def query_status_labels(self) -> list[str] | None:
        return self.source_query_runner.query_status_labels() if self.source_query_runner is not None else None

    @property
    def group_type_index(self) -> int | None:
        if not self.source_query_runner or not isinstance(self.source_query_runner, InsightActorsQueryRunner):
            return None

        return self.source_query_runner.group_type_index

    @property
    def is_session_aggregation(self) -> bool:
        if not self.source_query_runner or not isinstance(self.source_query_runner, InsightActorsQueryRunner):
            return False

        return self.source_query_runner.is_session_aggregation

    def determine_strategy(self) -> ActorStrategy:
        account_users_source = self._get_account_users_source()
        if account_users_source is not None:
            return account_users_source.get_actors_strategy(self.query, self.paginator)
        if self.group_type_index is not None:
            return GroupStrategy(
                self.group_type_index,
                team=self.team,
                query=self.query,
                paginator=self.paginator,
                user=self.user,
            )

        if self.is_session_aggregation:
            return SessionStrategy(
                team=self.team, query=self.query, paginator=self.paginator, user=self.user, modifiers=self.modifiers
            )

        return PersonStrategy(team=self.team, query=self.query, paginator=self.paginator, user=self.user)

    @staticmethod
    def _get_recordings(event_results: list, recordings_lookup: dict) -> list[dict]:
        return [
            {"session_id": session_id, "events": recordings_lookup[session_id]}
            for session_id in {event[2] for event in event_results}
            if session_id in recordings_lookup
        ]

    def _enrich_with_actors(
        self,
        results,
        actor_column_index,
        actors_lookup,
        recordings_column_index: Optional[int],
        recordings_lookup: Optional[dict[str, list[dict]]],
        events_distinct_id_lookup: Optional[dict[str, list[str]]],
    ) -> list:
        enriched = []

        for result in results:
            new_row = list(result)
            actor_id = str(result[actor_column_index])
            actor = actors_lookup.get(actor_id)
            if actor:
                new_row[actor_column_index] = actor
            else:
                actor_data: dict[str, Any] = {"id": actor_id}
                if self.group_type_index is not None:
                    actor_data["group_type_index"] = self.group_type_index
                else:
                    # Person stubs occur when the actor_id from ClickHouse can't be
                    # hydrated from Postgres — typically because the person was merged
                    # into another or deleted. Flag the row so CSV consumers can tell
                    # these apart from fully hydrated persons.
                    actor_data["is_unresolved"] = True
                if events_distinct_id_lookup is not None:
                    # Default to [] to keep the stub shape consistent — downstream CSV
                    # flattening calls len() on this and would crash on None.
                    actor_data["distinct_ids"] = events_distinct_id_lookup.get(actor_id) or []
                new_row[actor_column_index] = actor_data
            if recordings_column_index is not None and recordings_lookup is not None:
                new_row[recordings_column_index] = (
                    self._get_recordings(result[recordings_column_index], recordings_lookup) or []
                )

            enriched.append(new_row)

        return enriched

    def _enrich_session_actors_with_person_identity(self, results: Iterable[list], person_id_col_index: int) -> list:
        # Materialise so we can iterate twice (results may be an iterator)
        results_list = list(results)

        person_uuids = {str(row[person_id_col_index]) for row in results_list if row[person_id_col_index]}
        person_strategy = PersonStrategy(team=self.team, query=self.query, paginator=self.paginator, user=self.user)
        persons_lookup = person_strategy.get_actors(iter(person_uuids)) if person_uuids else {}

        enriched = []
        for row in results_list:
            result_row = list(row)
            person_uuid = str(result_row[person_id_col_index]) if result_row[person_id_col_index] else None
            result_row[person_id_col_index] = persons_lookup.get(person_uuid) if person_uuid else {}
            enriched.append(result_row)

        return enriched

    def prepare_recordings(
        self, column_name: str, input_columns: list[str]
    ) -> tuple[int | None, dict[str, list[dict]] | None]:
        if column_name not in ("person", "actor", "session") or "matched_recordings" not in input_columns:
            return None, None

        column_index_events = input_columns.index("matched_recordings")
        matching_events_list = itertools.chain.from_iterable(row[column_index_events] for row in self.paginator.results)
        return column_index_events, self.strategy.get_recordings(matching_events_list)

    def _calculate_internal(self) -> ActorsQueryResponse:
        account_users_source = self._get_account_users_source()
        response = self.paginator.execute_hogql_query(
            query_type="ActorsQuery",
            query=self.to_query(),
            team=self.team,
            user=self.user,
            timings=self.timings,
            modifiers=self.modifiers,
            context=self.build_hogql_context(),
            settings=account_users_source.get_actors_query_settings() if account_users_source else None,
        )
        input_columns = self.input_columns()
        missing_actors_count = None
        results: Sequence[list] | Iterator[list] = self.paginator.results

        enrich_columns = filter(lambda column: column in ("person", "group", "actor", "session"), input_columns)
        for column_name in enrich_columns:
            actor_column_index = input_columns.index(column_name)
            actor_ids = (row[actor_column_index] for row in self.paginator.results)
            actors_lookup = self.strategy.get_actors(actor_ids)
            person_uuid_to_event_distinct_ids = None

            if "event_distinct_ids" in input_columns:
                event_distinct_ids_index = input_columns.index("event_distinct_ids")
                person_uuid_to_event_distinct_ids = {
                    str(row[actor_column_index]): row[event_distinct_ids_index] for row in self.paginator.results
                }

            recordings_column_index, recordings_lookup = self.prepare_recordings(column_name, input_columns)

            missing_actors_count = len(self.paginator.results) - len(actors_lookup)
            results = self._enrich_with_actors(
                results,
                actor_column_index,
                actors_lookup,
                recordings_column_index,
                recordings_lookup,
                person_uuid_to_event_distinct_ids,
            )

        if self.is_session_aggregation and "person_id" in input_columns:
            person_id_col_index = input_columns.index("person_id")
            results = self._enrich_session_actors_with_person_identity(results, person_id_col_index)
            input_columns[person_id_col_index] = "person"

        for column_index, col in enumerate(input_columns):
            # convert tuple that gets returned into a dict
            if col.split("--")[0].strip() == "person_display_name":
                for index, result in enumerate(self.paginator.results):
                    row = list(self.paginator.results[index])
                    row[column_index] = {
                        "display_name": result[column_index][0],
                        "id": str(result[column_index][1]),
                    }
                    self.paginator.results[index] = row

        return ActorsQueryResponse(
            results=results,
            timings=response.timings,
            types=[t for _, t in response.types] if response.types else None,
            columns=input_columns,
            hogql=response.hogql,
            modifiers=self.modifiers,
            missing_actors_count=missing_actors_count,
            **self.paginator.response_params(),
        )

    def _calculate(self) -> ActorsQueryResponse:
        # `ActorsQuery.select` and `ActorsQuery.orderBy` are user-supplied HogQL strings,
        # parsed by `to_query()`. Tag here so platform sub-query callers (e.g.
        # `hogql_cohort_query._actors_query_from_source`) that invoke `to_query()` with
        # platform-constant select lists are not mis-attributed.
        tag_contains_user_hogql()
        # Search is the expensive arm of an actors query, so the surrounding SLO event needs to
        # separate it from a plain listing. Works for both entry points: `run()` opens a
        # query-service SLO, `/api/persons/` opens a persons-list one.
        tag_current_slo(has_search=bool(self.query.search), actor_type=self.strategy.field)
        try:
            self.calculating = True
            return self._calculate_internal()
        finally:
            self.calculating = False

    def validate(self) -> None:
        super().validate()
        if self.source_query_runner is not None:
            self.source_query_runner.validate()
        account_users_source = self._get_account_users_source()
        if account_users_source is not None:
            account_users_source.validate_actors_query(self.query)

    def input_columns(self) -> list[str]:
        strategy_input_cols = self.strategy.input_columns()
        if self.query.select:
            selected_columns = list(self.query.select)

            if (
                self.calculating
                and "event_distinct_ids" in strategy_input_cols
                and "event_distinct_ids" not in selected_columns
            ):
                selected_columns.append("event_distinct_ids")

            if self.calculating and self.is_session_aggregation and "person_id" not in selected_columns:
                selected_columns.append("person_id")

            return selected_columns

        return self.strategy.input_columns()

    # TODO: Figure out a more sure way of getting the actor id than using the alias or chain name
    def source_id_column(self, source_query: ast.SelectQuery | ast.SelectSetQuery) -> list[int | str] | None:
        # Figure out the id column of the source query, first column that has id in the name
        if isinstance(source_query, ast.SelectQuery):
            select = source_query.select
        else:
            select = next(extract_select_queries(source_query)).select

        for column in select:
            if isinstance(column, ast.Alias) and (column.alias in ("group_key", "actor_id", "person_id")):
                return [column.alias]

        for column in select:
            if isinstance(column, ast.Alias) and "id" in column.alias:
                return [column.alias]

            if isinstance(column, ast.Field) and any("id" in str(part).lower() for part in column.chain):
                return [str(part) for part in column.chain]

        # During cohort calculation the caller (print_cohort_hogql_query) can still resolve the
        # actor id from the source query's own table (events → person.id, persons → id). Return
        # None so it gets that chance instead of crashing static-cohort population outright.
        if self.limit_context == LimitContext.COHORT_CALCULATION:
            return None
        raise ValueError("Source query must have an id column")

    def source_distinct_id_column(self, source_query: ast.SelectQuery | ast.SelectSetQuery) -> str | None:
        if isinstance(source_query, ast.SelectQuery):
            select = source_query.select
        else:
            select = next(extract_select_queries(source_query)).select

        for column in select:
            if isinstance(column, ast.Alias) and (column.alias in ("event_distinct_ids")):
                return column.alias

        return None

    def source_table_join(self) -> ast.JoinExpr:
        assert self.source_query_runner is not None  # For type checking
        source_query = self.source_query_runner.to_actors_query()
        source_id_chain = self.source_id_column(source_query)
        if source_id_chain is None:
            raise ValueError("Source query must have an id column")
        source_alias = "source"

        return ast.JoinExpr(
            table=source_query,
            alias=source_alias,
            next_join=ast.JoinExpr(
                table=ast.Field(chain=[self.strategy.origin]),
                join_type="INNER JOIN",
                constraint=ast.JoinConstraint(
                    expr=ast.CompareOperation(
                        op=ast.CompareOperationOp.Eq,
                        left=ast.Field(chain=[self.strategy.origin, self.strategy.origin_id]),
                        right=ast.Field(chain=[source_alias, *source_id_chain]),
                    ),
                    constraint_type="ON",
                ),
            ),
        )

    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        with self.timings.measure("columns"):
            columns = []
            group_by = []
            aggregations = []
            person_display_name_indices = []
            for idx, expr in enumerate(self.input_columns()):
                if self._is_person_display_name_column(expr):
                    column = self._get_person_display_name_column()
                    person_display_name_indices.append(idx)
                else:
                    column = parse_expr(expr)

                if expr == "person.$delete":
                    column = ast.Constant(value=1)
                elif expr == self.strategy.field or expr == "actor":
                    column = ast.Field(chain=[self.strategy.origin_id])
                elif expr == "matched_recordings":
                    # the underlying query used to match recordings compares to a selection of "matched events"
                    # like `groupUniqArray(100)(tuple(timestamp, uuid, `$session_id`, `$window_id`)) AS matching_events`
                    # we look up valid session ids and match them against the session ids in matching events
                    column = ast.Field(chain=["matching_events"])

                columns.append(column)
                if has_aggregation(column):
                    aggregations.append(column)
                elif not isinstance(column, ast.Constant):
                    group_by.append(column)
            has_any_aggregation = len(aggregations) > 0

        with self.timings.measure("filters"):
            filter_conditions = self.strategy.filter_conditions()
            where_list = [expr for expr in filter_conditions if not has_aggregation(expr)]
            if len(where_list) == 0:
                where = None
            elif len(where_list) == 1:
                where = where_list[0]
            else:
                where = ast.And(exprs=where_list)

            having_list = [expr for expr in filter_conditions if has_aggregation(expr)]
            if len(having_list) == 0:
                having = None
            elif len(having_list) == 1:
                having = having_list[0]
            else:
                having = ast.And(exprs=having_list)

        order_by: list[ast.OrderExpr]
        with self.timings.measure("order"):
            if self.query.orderBy is not None:
                strategy_order_by = self.strategy.order_by()
                if strategy_order_by is not None:
                    order_by = strategy_order_by
                else:
                    order_by = []
                    for col in self.query.orderBy:
                        if self._is_person_display_name_column(col):
                            is_desc = col.upper().endswith("DESC")
                            if not person_display_name_indices:
                                order_expr = self._get_person_display_name_column()
                            else:
                                order_expr = ast.Constant(value=person_display_name_indices[0] + 1)

                            order_by.append(ast.OrderExpr(expr=order_expr, order="DESC" if is_desc else "ASC"))
                        else:
                            order_by.append(parse_order_expr(col, timings=self.timings))
            elif "count()" in self.input_columns():
                order_by = [ast.OrderExpr(expr=parse_expr("count()"), order="DESC")]
            elif len(aggregations) > 0:
                order_by = [ast.OrderExpr(expr=self._remove_aliases(aggregations[0]), order="DESC")]
            elif "created_at" in self.input_columns():
                if (
                    self.strategy.field == "person"
                    and self.user
                    and feature_enabled(
                        "drop-person-list-order-by",
                        distinct_id=str(self.user.distinct_id),
                        groups={"organization": str(self.user.organization.id)}
                        if self.user.organization and self.user.organization.id
                        else None,
                    )
                ):
                    order_by = [ast.OrderExpr(expr=ast.Field(chain=["id"]))]
                else:
                    order_by = [ast.OrderExpr(expr=ast.Field(chain=["created_at"]), order="DESC")]
            elif len(columns) > 0:
                order_by = [ast.OrderExpr(expr=self._remove_aliases(columns[0]), order="ASC")]
            else:
                order_by = []

        source_query: ast.SelectQuery | ast.SelectSetQuery | None = None
        with self.timings.measure("select"):
            select_query = ast.SelectQuery(
                select=columns,
                where=where,
                having=having,
                group_by=group_by if has_any_aggregation else None,
                order_by=order_by,
                settings=HogQLQuerySettings(
                    join_algorithm="auto", optimize_aggregation_in_order=self._get_account_users_source() is None
                ),
            )
            if not self.query.source:
                select_query.select_from = ast.JoinExpr(table=ast.Field(chain=[self.strategy.origin]))
            else:
                assert self.source_query_runner is not None  # For type checking
                source_query = self.source_query_runner.to_actors_query()
                source_id_chain = self.source_id_column(source_query)
                if source_id_chain is None:
                    # Cohort calculation with a source that exposes no id column: hand the source
                    # query back so the cohort calculator resolves the actor id from its table.
                    # Skipping the persons join is fine — we only need the set of actor ids.
                    return source_query
                source_distinct_id_column = self.source_distinct_id_column(source_query)
                source_alias = "source"

                # If we aren't joining with the origin, give the source the origin_id
                for source in (
                    [source_query] if isinstance(source_query, ast.SelectQuery) else source_query.select_queries()
                ):
                    source.select.append(
                        ast.Alias(alias=self.strategy.origin_id, expr=ast.Field(chain=source_id_chain))
                    )
                select_query.select_from = ast.JoinExpr(
                    table=source_query,
                    alias=source_alias,
                )
                # If we're calculating, which involves hydrating for the actors modal, we include event_distinct_ids
                # See https://github.com/PostHog/posthog/pull/27131
                if (
                    self.calculating
                    and isinstance(self.query.source, InsightActorsQuery)
                    and isinstance(self.query.source.source, TrendsQuery)
                    and source_distinct_id_column is not None
                    and all(getattr(field, "chain", None) != ["event_distinct_ids"] for field in select_query.select)
                ):
                    select_query.select.append(ast.Field(chain=[source_distinct_id_column]))

                if self._get_account_users_source() is None:
                    try:
                        # The compile only tests whether the source runs without the origin join. It resolves cohort
                        # references in its own context, so the caller compiles the query again from the original.
                        prepare_and_print_ast(
                            clone_expr(select_query),
                            context=self.build_hogql_context(
                                team=self.team,
                                enable_select_queries=True,
                                timings=self.timings,
                                modifiers=self.modifiers,
                            ),
                            dialect="clickhouse",
                        )
                        return select_query
                    except Exception:
                        pass

                origin = self.strategy.origin

                join_on: ast.Expr = ast.CompareOperation(
                    op=ast.CompareOperationOp.Eq,
                    left=ast.Field(chain=[origin, self.strategy.origin_id]),
                    right=ast.Field(chain=[source_alias, *source_id_chain]),
                )

                # For some of our users, the persons table is large. If we're looking for person,
                # help make the join smarter by limiting the people it has to look up
                # The persons table inlines `in` conditions on the join (see `persons.py`)
                # Funnels queries are very big. Don't do this for funnels as it blows up the query size.
                if isinstance(self.strategy, PersonStrategy) and not (
                    isinstance(self.source_query_runner, InsightActorsQueryRunner)
                    and isinstance(self.source_query_runner.source_runner, FunnelsQueryRunner)
                ):
                    join_on = ast.And(
                        exprs=[
                            join_on,
                            ast.CompareOperation(
                                left=ast.Field(chain=[origin, self.strategy.origin_id]),
                                right=ast.SelectQuery(
                                    select=[ast.Field(chain=[source_alias, *source_id_chain])],
                                    select_from=ast.JoinExpr(table=source_query, alias=source_alias),
                                ),
                                op=ast.CompareOperationOp.In,
                            ),
                        ]
                    )

                # remove id, which now comes from the origin
                for source in (
                    [source_query] if isinstance(source_query, ast.SelectQuery) else source_query.select_queries()
                ):
                    source.select.pop()
                select_query.select_from = ast.JoinExpr(
                    table=source_query,
                    alias=source_alias,
                    next_join=ast.JoinExpr(
                        table=ast.Field(chain=[origin]),
                        join_type="GLOBAL INNER JOIN" if self._get_account_users_source() is not None else "INNER JOIN",
                        constraint=ast.JoinConstraint(
                            expr=join_on,
                            constraint_type="ON",
                        ),
                    ),
                )

        account_users_source = self._get_account_users_source()
        return (
            account_users_source.prepare_actors_query(select_query, source_query)
            if account_users_source and source_query is not None
            else select_query
        )

    def to_actors_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        return self.to_query()

    def apply_dashboard_filters(self, dashboard_filter: DashboardFilter):
        if self.source_query_runner:
            self.source_query_runner.apply_dashboard_filters(dashboard_filter)

    def _remove_aliases(self, node: ast.Expr) -> ast.Expr:
        if isinstance(node, ast.Alias):
            return self._remove_aliases(node.expr)
        return node

    def _get_person_display_name_column(self) -> ast.Expr:
        account_users_source = self._get_account_users_source()
        if account_users_source is not None:
            return account_users_source.get_person_display_name_column()
        property_keys = self.team.person_display_name_properties or PERSON_DEFAULT_DISPLAY_NAME_PROPERTIES
        props = person_display_name_property_exprs(property_keys, "properties")
        # nosemgrep: hogql-fstring-audit (property_keys from team config is admin-only, not user input)
        return parse_expr(f"(coalesce({', '.join([*props, 'toString(id)'])}), toString(id))")

    @staticmethod
    def _is_person_display_name_column(expr: str) -> bool:
        return expr.split("--")[0].strip() == "person_display_name"
