from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import field
from datetime import datetime
from functools import cache, reduce
from operator import or_
from typing import TYPE_CHECKING, Any, Optional

from django.db.models import Q

from pydantic import BaseModel

from posthog.schema import (
    DataWarehouseNode,
    EntityType,
    FunnelsDataWarehouseNode,
    HogQLQuery,
    HogQLQueryModifiers,
    LifecycleDataWarehouseNode,
    MarketingAnalyticsRecommendationsQuery,
    MarketingAnalyticsSearchQuery,
    RetentionEntity,
)

from posthog.dataclasses import frozen

from products.access_control.backend.facade.user_access_control import RESOURCE_FALLBACK_MAP

if TYPE_CHECKING:
    from posthog.hogql import ast
    from posthog.hogql.database.s3_table import S3Table

    from posthog.models import Team


# `system.information_schema` tables whose rows/columns are gated behind `data_catalog` read access
# (see `_can_read_catalog` in information_schema.py): `tables` carries the certification mark,
# `relationships` carries proposal reasoning, `metrics` is entirely catalog-governed, and
# `certifications` / `relationship_proposals` are the fully catalog-governed review queues. A query
# touching any of these must partition the cache by `data_catalog` access, or an allowed user's cached
# rows would be served to a denied user on a cache hit.
_DATA_CATALOG_INFORMATION_SCHEMA_TABLES = frozenset(
    {
        "system.information_schema.tables",
        "system.information_schema.relationships",
        "system.information_schema.metrics",
        "system.information_schema.certifications",
        "system.information_schema.relationship_proposals",
    }
)

# `system.information_schema` tables gated behind warehouse read access (see
# `_can_read_data_quality` in information_schema.py). They carry check definitions, run outcomes, and
# per-subject health. A query touching any of these must partition the cache by warehouse access,
# or an allowed user's cached rows would be served to a denied user on a cache hit.
_DATA_QUALITY_INFORMATION_SCHEMA_TABLES = frozenset(
    {
        "system.information_schema.data_quality_checks",
        "system.information_schema.data_quality_check_runs",
        "system.information_schema.data_quality_health",
    }
)

_ACCOUNT_COMMUNICATION_LAZY_FIELDS = frozenset({"email_threads", "support_tickets"})

# Scopes a system table's rows depend on beyond its own `access_scope`, because its visibility rules
# read another access-controlled table, or because it declares no scope of its own.
# `system.activity_logs` limits Canvas rows to the canvases in `system.canvases`, and v2 board rows to
# `system._dashboard_v2_boards` (see activity_log_visibility.py), so its rows follow the caller's Canvas
# and dashboard grants: without partitioning on both too, two users with identical activity-log access
# but different grants share one cache key, and the narrower one is served the wider one's rows.
_TRANSITIVE_SYSTEM_TABLE_SCOPES: dict[str, frozenset[str]] = {
    "system.activity_logs": frozenset({"canvas", "dashboard"}),
    # These predicates resolve scoped parents at execution, after a cache hit would return.
    # Keep row filtering on the parent so its creator exemption also applies to junction rows.
    "system._account_tagged_items": frozenset({"account"}),
    "system._account_resource_notebooks": frozenset({"account"}),
    # Thread rows are kept only when a link reaches an account the reader can see.
    "system._account_email_threads": frozenset({"account"}),
    "system._account_email_thread_links": frozenset({"account"}),
    "system._ticket_tagged_items": frozenset({"ticket"}),
    "system._ticket_assignments": frozenset({"ticket"}),
    "system._ticket_assignee_roles": frozenset({"ticket"}),
    "system._event_definition_tagged_items": frozenset({"event_definition"}),
    "system._property_definition_tagged_items": frozenset({"property_definition"}),
    # Task predicates need these public channel and Slack task IDs even under object-only task grants.
    "system._task_public_channels": frozenset({"task"}),
    "system._task_public_slack_tasks": frozenset({"task"}),
    "system.customer_tasks": frozenset({"account"}),
    # Insight alerts are readable only with their insight, so the reader's insight rules decide their rows.
    "system.alerts": frozenset({"insight"}),
    "system._insight_alert_rows": frozenset({"insight"}),
    "system._platform_insight_alerts": frozenset({"insight"}),
    "system._platform_insight_alert_instances": frozenset({"insight"}),
    "system.alert_checks": frozenset({"insight"}),
    # A ClickHouse table with no scope of its own, which reads only the checks of `system._platform_insight_alerts`.
    "system._platform_insight_alert_events": frozenset({"alert", "insight"}),
    "system.alert_investigations": frozenset({"insight"}),
    "system._insight_alert_investigation_rows": frozenset({"insight"}),
    "system._alert_investigation_notebooks": frozenset({"insight"}),
}


@frozen
class _SavedViewRow:
    """The saved-query fields `models_namespace_chain` reads, loaded without the model instance."""

    name: str
    origin: str | None
    managed_viewset_id: object | None


@frozen(frozen=False)
class _VirtualFieldCache:
    """Holds the team's virtual field graph once a walk loads it, shared by every fingerprint of one query."""

    graph: VirtualFieldGraph | None = None


@frozen(frozen=False)
class _WarehouseCatalog:
    """Warehouse reads shared by one fingerprint and every view definition it walks.

    Without it each nested view re-reads the team's whole table catalog, and a view that several
    other views read is walked once per path to it, so a dashboard over layered views spends
    minutes here before it can read a single cached result."""

    team_id: int
    table_names: set[str] = field(default_factory=set)
    looked_up_table_names: set[str] = field(default_factory=set)
    view_queries: dict[str, object] = field(default_factory=dict)
    looked_up_names: set[str] = field(default_factory=set)
    walked_views: set[str] = field(default_factory=set)
    virtual_fields: _VirtualFieldCache = field(default_factory=_VirtualFieldCache)
    # The names this walk's own definitions read. Lookups are shared across walks, so a check on one
    # materialized view must not see the names another view's walk looked up.
    read_names: set[str] = field(default_factory=set)
    # The scoped `system.*` tables those definitions read, which a materialized copy holds the rows of.
    system_read_names: set[str] = field(default_factory=set)

    def for_next_fingerprint(self) -> _WarehouseCatalog:
        """A catalog that reuses these name lookups but walks views afresh. Walked views must not carry
        over: a later query that reads an already walked view would skip it and drop the scopes it reads
        from its cache key."""
        return _WarehouseCatalog(
            team_id=self.team_id,
            table_names=self.table_names,
            looked_up_table_names=self.looked_up_table_names,
            view_queries=self.view_queries,
            looked_up_names=self.looked_up_names,
            virtual_fields=self.virtual_fields,
        )

    def has_table(self, names: set[str]) -> bool:
        # Deferred to break the query_runner -> this module -> hogql import cycle.
        from posthog.hogql.database.database import get_data_warehouse_table_name  # noqa: PLC0415

        from products.warehouse_sources.backend.facade.models import DataWarehouseTable  # noqa: PLC0415

        unknown_names = names - self.looked_up_table_names
        if unknown_names:
            # This runs on every cache hit, so load only candidate tables, not the whole catalog. Both
            # queryable forms end with the table's name, so a suffix match finds every candidate.
            # Python and Postgres case folding can disagree outside ASCII, so non-ASCII names always load.
            suffix_filter = reduce(or_, (Q(name__iendswith=name.rsplit(".", 1)[-1]) for name in unknown_names))
            for table in (
                DataWarehouseTable.objects.filter(suffix_filter | Q(name__regex=r"[^ -~]"), team_id=self.team_id)
                .exclude(deleted=True)
                # clear the manager's created_by/schema eager-loads: select_related chains additively,
                # so without this the .only() below raises FieldError (created_by deferred + traversed)
                .select_related(None)
                .prefetch_related(None)
                .select_related("external_data_source")
                .only(
                    "name",
                    "external_data_source__source_type",
                    "external_data_source__prefix",
                    "external_data_source__access_method",
                )
            ):
                # External tables are queryable under BOTH their raw name and the prefixed
                # source_type.prefix.table key (see database.py schema build), so match either form —
                # otherwise a denied user could read an allowed user's cached rows via the raw name.
                self.table_names.add(table.name)
                self.table_names.add(get_data_warehouse_table_name(table.external_data_source, table.name))
            self.looked_up_table_names |= unknown_names
        return bool(names & self.table_names)

    def get_views(self, names: set[str]) -> list[tuple[str, object]]:
        # Deferred to break the query_runner -> this module -> hogql import cycle.
        from posthog.hogql.database.database import models_namespace_chain  # noqa: PLC0415

        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415

        self.read_names |= names
        unknown_names = names - self.looked_up_names
        if unknown_names:
            # An authored model is also queryable as `models.<stored name>` (see the schema build in
            # database.py), so load the stored names of those reads in the same query. Without them the
            # alias matches no row, the query carries no warehouse scope, and a user denied the model is
            # served an allowed user's cached rows on a hit, together with whatever the definition reads.
            stored_names = {name: name.removeprefix("models.") for name in unknown_names if name.startswith("models.")}
            rows = {
                name: (_SavedViewRow(name=name, origin=origin, managed_viewset_id=managed_viewset_id), query)
                for name, query, origin, managed_viewset_id in DataWarehouseSavedQuery.objects.filter(
                    team_id=self.team_id, name__in=unknown_names | set(stored_names.values())
                )
                .exclude(deleted=True)
                .values_list("name", "query", "origin", "managed_viewset_id")
            }
            for name in unknown_names:
                found = rows.get(name)
                if found is None:
                    # The derived slot takes the name only when no stored row holds it, and only for the
                    # rows that get one, so the eligibility rule has a single definition.
                    stored_name = stored_names.get(name)
                    candidate = rows.get(stored_name) if stored_name else None
                    if candidate is not None and models_namespace_chain(candidate[0]) == name.split("."):
                        found = candidate
                if found is not None:
                    self.view_queries[name] = found[1]
            self.looked_up_names |= unknown_names
        return [(name, self.view_queries[name]) for name in sorted(names) if name in self.view_queries]


# Catalogs per team for the queries fingerprinted inside `shared_warehouse_lookups`. None outside it,
# so nothing outside an explicit scope, such as a long-lived worker, reuses a lookup.
_shared_catalogs: ContextVar[dict[int, _WarehouseCatalog] | None] = ContextVar(
    "shared_warehouse_catalogs", default=None
)


@contextmanager
def shared_warehouse_lookups() -> Iterator[None]:
    """Share warehouse name lookups between the queries fingerprinted inside the block.

    A dashboard fingerprints every tile's query to find its cached result, and each raw HogQL tile
    otherwise looks up the names it reads in Postgres again. Inside the block a name is looked up once."""
    token = _shared_catalogs.set({})
    try:
        yield
    finally:
        _shared_catalogs.reset(token)


def warehouse_lookups(team_id: int) -> _WarehouseCatalog:
    """Name lookups to pass as `_catalog.for_next_fingerprint()` to several walks in one query."""
    return _WarehouseCatalog(team_id=team_id)


def preload_warehouse_lookups(team_id: int, hogql_queries: Iterable[str]) -> None:
    """Look up every name the given queries read, and every name the views they read go on to read, in
    one round trip per level of view nesting. Does nothing outside `shared_warehouse_lookups`.

    The shared catalog otherwise looks a name up the first time a query reads it, so a dashboard whose
    tiles read different views and tables still spends a round trip per tile."""
    # Deferred to break the query_runner -> this module -> hogql import cycle.
    from posthog.hogql.database.schema.system import access_controlled_system_tables  # noqa: PLC0415
    from posthog.hogql.metadata import get_table_names  # noqa: PLC0415
    from posthog.hogql.parser import parse_select  # noqa: PLC0415

    shared = _shared_catalogs.get()
    if shared is None:
        return
    catalog = shared.setdefault(team_id, _WarehouseCatalog(team_id=team_id))
    system_names = {f"system.{name}" for name in access_controlled_system_tables()}

    def names_read_by(sql_queries: Iterable[object]) -> set[str]:
        names: set[str] = set()
        for sql in sql_queries:
            if not isinstance(sql, str):
                continue
            try:
                names |= set(get_table_names(parse_select(sql)))
            # Broad on purpose: the parser can raise ValueError or RecursionError, and this runs outside the
            # per-tile error handling. The tile's own fingerprint reports the failure as an error tile.
            except Exception:
                continue
        return names - system_names

    names = names_read_by(hogql_queries)
    if names:
        catalog.has_table(names)
    walked: set[str] = set()
    while names:
        views = [(name, query) for name, query in catalog.get_views(names) if name not in walked]
        walked |= {name for name, _ in views}
        names = names_read_by(query.get("query") if isinstance(query, dict) else None for _, query in views)
        names -= catalog.looked_up_names


def _catalog_for_fingerprint(team_id: int) -> _WarehouseCatalog:
    shared = _shared_catalogs.get()
    if shared is None:
        return _WarehouseCatalog(team_id=team_id)
    if team_id not in shared:
        shared[team_id] = _WarehouseCatalog(team_id=team_id)
    return shared[team_id].for_next_fingerprint()


def queried_access_controlled_resources(
    query: BaseModel,
    team: Team,
    *,
    bypassed_scopes: frozenset[str] = frozenset(),
    modifiers: HogQLQueryModifiers | None = None,
    _catalog: Optional[_WarehouseCatalog] = None,
) -> Optional[set[str]]:
    """The set of access-control scope names a query reads, e.g. "notebook", "warehouse_table".
    Empty when the query reads no access-controlled table.
    None when the query is malformed or unparseable.

    This drives query-cache partitioning: a denied object the query reads must change the cache key,
    otherwise a denied user could be served an allowed user's cached rows on a cache hit (the hit
    short-circuits the schema strip that would otherwise raise "You don't have access to table").

    `bypassed_scopes` are the scopes whose access control the principal bypasses on warehouse objects.
    A bypassed scope is left out, and so is the parent it falls back to through `RESOURCE_FALLBACK_MAP`,
    because the principal never reaches those rules. A system table that carries a bypassed scope keeps
    it: system tables gate such a principal on its readable scopes, not on warehouse access control.

    `_catalog` carries the warehouse reads and the saved views already walked into nested calls. Each
    view is walked once per fingerprint: its scopes join the top-level result the first time, so a
    later path to it adds nothing, and views that reference each other end."""

    # Deferred to break the query_runner -> this module -> hogql import cycle.
    from posthog.hogql.database.database import (  # noqa: PLC0415
        access_controlled_posthog_tables,
        system_table_reads_under,
    )
    from posthog.hogql.database.schema.system import access_controlled_system_tables  # noqa: PLC0415
    from posthog.hogql.errors import BaseHogQLError  # noqa: PLC0415
    from posthog.hogql.metadata import TableCollector  # noqa: PLC0415
    from posthog.hogql.parser import parse_expr, parse_select  # noqa: PLC0415
    from posthog.hogql.visitor import GetFieldsTraverser  # noqa: PLC0415

    catalog = _catalog or _catalog_for_fingerprint(team.pk)

    # The macro can read tables through encoded actor queries, actions, and cohorts. Until those
    # references are expanded here, conservatively partition on every access-control scope.
    if _contains_insight_selection(
        [query, modifiers if modifiers is not None else team.modifiers], team.test_account_filters
    ):
        return None

    if getattr(query, "kind", None) == "AccountsTableQuery":
        return _with_fallback_parents({"account"}, bypassed_scopes)

    if getattr(query, "kind", None) == "AccountsQuery":
        expressions = [
            *(getattr(query, "select", None) or []),
            *(getattr(query, "metrics", None) or []),
            *(getattr(query, "orderBy", None) or []),
        ]
        filter_expression = getattr(query, "filterExpression", None)
        if filter_expression:
            expressions.append(filter_expression)
        try:
            parsed = [parse_expr(expression) for expression in expressions]
        except BaseHogQLError:
            return None
        if any(_has_query_tag(node) or _has_subquery(node) for node in parsed):
            return None  # what a subquery or query tag reads isn't a field name -> fail closed
        fields = [field for node in parsed for field in GetFieldsTraverser(node).fields]
        account_scopes = {"account"}
        if any(any(str(segment) in _ACCOUNT_COMMUNICATION_LAZY_FIELDS for segment in field.chain) for field in fields):
            account_scopes.add("ticket")
        return _with_fallback_parents(account_scopes, bypassed_scopes)

    # Raw HogQL is the only query that references system.* and warehouse tables by name
    if getattr(query, "kind", None) == "HogQLQuery":
        sql = getattr(query, "query", None)
        if not isinstance(sql, str):
            return None
        try:
            select = parse_select(sql)
        except BaseHogQLError:
            return None  # unparseable -> fail closed

        if _has_placeholder_table(select):
            return None  # the table is unknown until the placeholder expands -> fail closed
        if _has_query_tag(select):
            return None  # a query tag's tables appear only when it expands -> fail closed

        collector = TableCollector()
        collector.visit(select)
        system_scopes = {
            **{f"system.{name}": scope for name, scope in access_controlled_system_tables().items()},
            **access_controlled_posthog_tables(),
        }
        scopes: set[str] = {system_scopes[name] for name in collector.table_names if name in system_scopes}
        scopes_from_system_tables = set(scopes)
        catalog.system_read_names |= {
            name for name in collector.table_names if name.startswith("system.") and name in system_scopes
        }

        # Cache partitioning runs before lazy joins resolve, so their resource scopes do not appear as table names yet.
        if "system.accounts" in collector.table_names and any(
            any(str(segment) in _ACCOUNT_COMMUNICATION_LAZY_FIELDS for segment in field.chain)
            for field in GetFieldsTraverser(select).fields
        ):
            scopes.add("ticket")
            # The lazy fields join the ticket tables unnamed, so a stored result of them holds their rows.
            catalog.system_read_names |= system_table_reads_under({"ticket"})

        for name in collector.table_names:
            transitive = _TRANSITIVE_SYSTEM_TABLE_SCOPES.get(name, frozenset())
            scopes |= transitive
            catalog.system_read_names |= system_table_reads_under(transitive)

        # The catalog-enriched information_schema tables aren't PostgresTables, so they're absent from
        # `access_controlled_system_tables()`; gate them explicitly on `data_catalog` read access.
        if collector.table_names & _DATA_CATALOG_INFORMATION_SCHEMA_TABLES:
            scopes.add("data_catalog")
            # Their row visibility also depends on per-object warehouse denials (`_catalog_table_visible`
            # and referenced-table filtering hide rows for sources/views the caller can't see), so
            # partition on warehouse access too. Without this, two `data_catalog` users with different
            # source grants share a cache key and the denied one is served the allowed one's certification
            # notes / proposal evidence on a hit. The specific denied object IDs fold into the key via
            # AnalyticsQueryRunner._get_object_access_restrictions.
            scopes.add("warehouse_table")
            scopes.add("warehouse_view")
            # Rows that reference a `posthog.*` product table are hidden from callers denied its resource.
            scopes |= set(access_controlled_posthog_tables().values())

        # The data-quality information_schema tables are gated on warehouse read access, and their
        # rows are hidden per the caller's warehouse-object denials (the loaders drop a
        # check/run/health row whose subject table or view the caller can't see). Without this, two
        # users with different warehouse grants share a cache key and the denied one is served the
        # allowed one's check configs and run counts on a hit. The specific denied object IDs fold
        # into the key via AnalyticsQueryRunner._get_object_access_restrictions.
        if collector.table_names & _DATA_QUALITY_INFORMATION_SCHEMA_TABLES:
            scopes.add("data_catalog")
            scopes.add("warehouse_table")
            scopes.add("warehouse_view")
            scopes |= set(access_controlled_posthog_tables().values())

        # Connection-scoped queries read the external source's upstream data directly. Their tables
        # are virtual (named by ExternalDataSchema.name) or physical direct rows, which the
        # warehouse-table name lookup below can't reliably match — so fail closed and partition the
        # cache by both gates execution enforces: source viewer access (the connection resolver) and
        # backing warehouse-table access (the virtual-table build). Without this, a denied user
        # could be served an allowed user's cached upstream rows on a cache hit.
        if getattr(query, "connectionId", None):
            scopes.add("external_data_source")
            scopes.add("warehouse_table")

        # Warehouse tables/views are per-team and dynamic, and the HogQL schema isn't built here (the
        # fingerprint runs before any database), so resolve referenced warehouse objects with a light
        # name lookup. We only add the scope here; the specific denied object IDs are folded into the
        # cache key by AnalyticsQueryRunner._get_object_access_restrictions.
        non_system_names = collector.table_names - set(system_scopes)
        if non_system_names:
            views = catalog.get_views(non_system_names)
            # Inside a view walk the parent view already added warehouse_table, so skip the table lookup.
            if not views and _catalog is None and catalog.has_table(non_system_names):
                scopes.add("warehouse_table")
            if views:
                scopes.add("warehouse_view")
                # A non-materialized view re-resolves to its underlying warehouse tables at execution.
                # A cache hit skips that resolution, so fold warehouse_table denials into the key too —
                # otherwise a user denied an underlying table could be served a cached view result.
                scopes.add("warehouse_table")
            # A cache hit also skips the access check on the system tables a definition reads. Materialized
            # views are walked too, since they expand to their definition unless the query reads materialized views.
            for view_name, view_query in views:
                if view_name in catalog.walked_views:
                    continue
                catalog.walked_views.add(view_name)
                view_sql = view_query.get("query") if isinstance(view_query, dict) else None
                if not isinstance(view_sql, str):
                    return None  # a view without a definition cannot expand -> fail closed
                nested = queried_access_controlled_resources(
                    HogQLQuery(query=view_sql),
                    team,
                    bypassed_scopes=bypassed_scopes,
                    modifiers=modifiers,
                    _catalog=catalog,
                )
                if nested is None:
                    return None
                scopes |= nested
                # A nested result keeps a bypassed scope only when a system table carries it.
                scopes_from_system_tables |= nested & bypassed_scopes

        return _with_fallback_parents(scopes, bypassed_scopes) - (bypassed_scopes - scopes_from_system_tables)

    # Structured queries can reference warehouse tables without a HogQLQuery in their tree.
    if not _references_data_warehouse(query):
        return set()
    # Its scope is kept even when bypassed on warehouse objects, as for tables a HogQL query names.
    table_scopes = {
        scope
        for table_name in _data_warehouse_table_names(query)
        if (scope := access_controlled_posthog_tables().get(table_name)) is not None
    }
    return _with_fallback_parents({"warehouse_table", "warehouse_view"} | table_scopes, bypassed_scopes) - (
        bypassed_scopes - table_scopes
    )


def _contains_insight_selection(value, test_account_filters=None) -> bool:
    if isinstance(value, BaseModel):
        value = value.__dict__
    if isinstance(value, (list, tuple)):
        return any(_contains_insight_selection(field, test_account_filters) for field in value)
    if not isinstance(value, dict):
        return False

    if (value.get("filterTestAccounts") or value.get("filter_test_accounts")) and _contains_insight_selection(
        test_account_filters
    ):
        return True

    expressions = []
    if value.get("kind") == "HogQLQuery":
        expressions.append(value.get("query"))
    if value.get("type") in ("hogql", "event_metadata"):
        expressions.extend(value.get(field) for field in ("key", "property"))
    if value.get("breakdown_type") in ("hogql", "event_metadata"):
        expressions.append(value.get("breakdown"))
    # These query fields contain expressions; property values and request metadata are literals.
    expressions.extend(
        value.get(field)
        for field in (
            "select",
            "orderBy",
            "groupBy",
            "where",
            "having",
            "filterExpression",
            "metrics",
            "formula",
            "math_hogql",
            "pathsHogQLExpression",
            "funnelAggregateByHogQL",
            "id_field",
            "timestamp_field",
            "distinct_id_field",
            "aggregation_target_field",
            "created_at_field",
            "hogql",
        )
    )
    return any(_hogql_contains_insight_selection(expr) for expr in expressions) or any(
        _contains_insight_selection(field, test_account_filters)
        for name, field in value.items()
        if name not in ("tags", "name", "value")
    )


def _hogql_contains_insight_selection(value) -> bool:
    from posthog.hogql.errors import BaseHogQLError  # noqa: PLC0415
    from posthog.hogql.functions.insight_selection import InsightSelectionFinder  # noqa: PLC0415
    from posthog.hogql.parser import parse_expr, parse_order_expr, parse_select  # noqa: PLC0415

    if isinstance(value, (list, tuple)):
        return any(_hogql_contains_insight_selection(field) for field in value)
    if not isinstance(value, str) or ("(" not in value and "<" not in value):
        return False
    # Quoted function names use the same decoding as execution. Unknown syntax fails closed.
    for parser in (parse_expr, parse_select, parse_order_expr):
        try:
            finder = InsightSelectionFinder(parser(value))
            # Query tags expand structured queries and saved filters outside the outer table scan.
            return finder.found or finder.has_query_tags
        except BaseHogQLError:
            pass
    return True


def legacy_result_read_scopes(
    query: BaseModel, team: Team, *, inconclusive_system_reads: Callable[[], Collection[str]] | None = None
) -> list[str]:
    """The gated product resources a result stored before read scopes were recorded may hold, judged from its query.

    A saved view's definition can have changed since the result was computed, so a query that reads any saved
    view is held to every gated resource, as is a query that can't be analysed. Only a principal denied one of
    those resources pays for this, with a recompute.

    A query that can't be analysed may have read any system table, but holding it to all of them would deny it to
    every member. `inconclusive_system_reads` names the ones it is held to instead, such as those its runner could
    read.
    """
    # Deferred to break the query_runner -> this module -> hogql import cycle.
    from posthog.hogql.database.database import (  # noqa: PLC0415
        access_controlled_posthog_tables,
        copyable_system_table_reads,
        system_table_reads,
    )

    gated = set(access_controlled_posthog_tables().values())
    catalog = _catalog_for_fingerprint(team.pk)
    queried = queried_access_controlled_resources(query, team, _catalog=catalog)
    if queried is None:
        return sorted(gated | set(inconclusive_system_reads() if inconclusive_system_reads is not None else ()))
    # The walk follows saved views, so these include the system tables the views it read go on to read.
    system_reads = system_table_reads(catalog.system_read_names)
    if "warehouse_view" in queried:
        # A materialized view or a warehouse join can hold system rows its text never names.
        return sorted(gated | system_reads | copyable_system_table_reads())
    return sorted((queried & gated) | system_reads)


def _with_fallback_parents(scopes: set[str], bypassed_scopes: frozenset[str]) -> set[str]:
    """Add the parent of every scope that resolves through one, since the parent's rules decide the
    child's access. A bypassed child's parent is not added: the principal never reaches its rules.

    Only RESOURCE_FALLBACK_MAP. RESOURCE_INHERITANCE_MAP substitutes the parent's access for the
    child's rather than adding rules of its own, so there is nothing extra to partition on.
    """
    return scopes | {
        parent for child, parent in RESOURCE_FALLBACK_MAP.items() if child in scopes and child not in bypassed_scopes
    }


def _has_placeholder_table(select: ast.SelectQuery | ast.SelectSetQuery) -> bool:
    # Deferred to break the query_runner -> this module -> hogql import cycle.
    from posthog.hogql import ast  # noqa: PLC0415
    from posthog.hogql.visitor import TraversingVisitor  # noqa: PLC0415

    class _PlaceholderTableFinder(TraversingVisitor):
        found = False

        def visit_join_expr(self, node: ast.JoinExpr) -> None:
            if isinstance(node.table, ast.Placeholder):
                self.found = True
            super().visit_join_expr(node)

    finder = _PlaceholderTableFinder()
    finder.visit(select)
    return finder.found


def _has_subquery(node: ast.AST) -> bool:
    # Deferred to break the query_runner -> this module -> hogql import cycle.
    from posthog.hogql.visitor import TraversingVisitor  # noqa: PLC0415

    class _SubqueryFinder(TraversingVisitor):
        found = False

        def visit_select_query(self, node: ast.SelectQuery) -> None:
            self.found = True

        def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
            self.found = True

    finder = _SubqueryFinder()
    finder.visit(node)
    return finder.found


def _has_query_tag(node: ast.AST) -> bool:
    """True when a HogQLX tag anywhere in the tree expands to a query, which can read any table."""
    # Deferred to break the query_runner -> this module -> hogql import cycle.
    from posthog.hogql.hogqlx import HOGQLX_COMPONENTS, HOGQLX_TAGS  # noqa: PLC0415
    from posthog.hogql.visitor import TraversingVisitor  # noqa: PLC0415

    class _QueryTagFinder(TraversingVisitor):
        found = False

        def visit_hogqlx_tag(self, node: ast.HogQLXTag) -> None:
            if node.kind not in HOGQLX_TAGS and node.kind not in HOGQLX_COMPONENTS:
                self.found = True
            super().visit_hogqlx_tag(node)

    finder = _QueryTagFinder()
    finder.visit(node)
    return finder.found


def _data_warehouse_table_names(value: object) -> Iterator[str]:
    """Table names read by the warehouse nodes anywhere in a structured query's tree."""
    if isinstance(value, (DataWarehouseNode, FunnelsDataWarehouseNode, LifecycleDataWarehouseNode)):
        yield value.table_name
    elif isinstance(value, RetentionEntity) and value.type == EntityType.DATA_WAREHOUSE:
        if value.table_name:
            yield value.table_name
        elif isinstance(value.id, str):
            yield value.id
    elif isinstance(value, BaseModel):
        for item in value.__dict__.values():
            yield from _data_warehouse_table_names(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _data_warehouse_table_names(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _data_warehouse_table_names(item)


def _references_data_warehouse(value) -> bool:
    """True if a structured query reads warehouse data anywhere in its tree."""
    if isinstance(value, (DataWarehouseNode, FunnelsDataWarehouseNode, LifecycleDataWarehouseNode)):
        return True
    if isinstance(value, MarketingAnalyticsSearchQuery):
        return bool(value.sources)
    if isinstance(value, MarketingAnalyticsRecommendationsQuery):
        # No sources means the runner reads every synced source in the project.
        return value.sources is None or bool(value.sources)
    if isinstance(value, RetentionEntity) and value.type == EntityType.DATA_WAREHOUSE:
        return True
    if isinstance(value, BaseModel):
        return any(_references_data_warehouse(field) for field in value.__dict__.values())
    if isinstance(value, (list, tuple)):
        return any(_references_data_warehouse(item) for item in value)
    if isinstance(value, dict):
        return any(_references_data_warehouse(item) for item in value.values())
    return False


def materialized_view_read_scopes(
    table: S3Table, team: Team, lookups: _WarehouseCatalog | None = None
) -> frozenset[str]:
    """The resources gating `posthog.*` tables that a materialized view's definition reads, at any depth.

    The materialized copy holds those rows but resolves as a plain S3 table, so it is gated on what its
    definition reads instead. It fails closed on every gated resource when the walk can't read the definition,
    or when it or a view it reads changed after the copy was built, since the copy may hold what the old one read.
    `lookups` comes from `warehouse_lookups` and shares name lookups between the views one query reads.
    """
    from posthog.hogql.database.database import (  # noqa: PLC0415
        PRODUCT_RESOURCE_TABLES,
        access_controlled_posthog_tables,
        copyable_system_table_reads,
        system_table_reads,
        system_table_reads_under,
    )

    if table.saved_query_id is None:
        return frozenset()
    # Deferred: posthog.schema is heavy, and the walk imports hogql back.
    from posthog.schema import HogQLQuery  # noqa: PLC0415

    gated_tables = access_controlled_posthog_tables()
    copyable_system_reads = copyable_system_table_reads()
    gated = frozenset(gated_tables.values()) | frozenset(PRODUCT_RESOURCE_TABLES) | copyable_system_reads
    # A backing table read under its own name carries the view's id but not its definition.
    definition = table.saved_query_sql or _saved_query_definition(table.saved_query_id, team.pk)
    if definition is None:
        return gated
    catalog = (lookups or warehouse_lookups(team.pk)).for_next_fingerprint()
    scopes = queried_access_controlled_resources(HogQLQuery(query=definition), team, _catalog=catalog)
    if scopes is None:
        return gated
    definitions = [definition]
    for name in catalog.walked_views:
        view_query = catalog.view_queries.get(name)
        if isinstance(view_query, dict) and isinstance(view_query.get("query"), str):
            definitions.append(view_query["query"])
    # The root `logs` tables carry no access scope, so a join to one is gated by name.
    product_tables = frozenset(name for names in PRODUCT_RESOURCE_TABLES.values() for name in names)
    walk = _walk_virtual_fields(
        definitions, catalog, frozenset(gated_tables) | product_tables | copyable_system_reads, team
    )
    if walk is None:
        return gated
    # A view reached only through a join or foreign key can be edited or recreated after the build too.
    fresh_as_of = _copy_fresh_as_of(table.saved_query_id, walk.read_names | walk.reached_views, team)
    if fresh_as_of is None:
        return gated
    # A name that resolves to nothing, such as a view renamed after the build (renames aren't in the activity
    # log), still names whatever the copy read through it.
    if _reads_a_name_that_resolves_to_nothing(walk.read_names, catalog, team, fresh_as_of):
        return gated
    # The root `logs` tables carry no access scope of their own, so the walk can't map them to a resource.
    read_products = {
        resource for resource, names in PRODUCT_RESOURCE_TABLES.items() if not walk.read_names.isdisjoint(names)
    }
    built_from = _build_read_scopes(table.saved_query_id, walk.read_names | walk.reached_views, team)
    system_reads = (
        system_table_reads(catalog.system_read_names) | system_table_reads_under(scopes)
    ) & copyable_system_reads
    return frozenset(((scopes | built_from) & gated) | read_products | system_reads)


def _build_read_scopes(saved_query_id: str, view_names: Collection[str], team: Team) -> frozenset[str]:
    """What the builds behind the copy read, and the builds of the materialized views it read from.

    The walk only sees today's definitions, while the copy still holds rows an earlier build read: through
    an upstream copy built from an older definition, or through a view renamed or removed since. An
    incremental run appends to the rows before it, so every run since the last full refresh counts.
    Runs from before scopes were recorded add nothing, which leaves those copies to the walk alone.
    """
    from django.db.models import Max, Q  # noqa: PLC0415

    from products.data_modeling.backend.facade.models import (  # noqa: PLC0415
        DataModelingJob,
        DataModelingJobEngine,
        DataModelingJobRunMode,
        DataModelingJobStatus,
        DataWarehouseSavedQuery,
    )

    names = {name.removeprefix("models.") for name in view_names} | set(view_names)
    # Deleted views count too: the copy may hold what a build read from them before they went.
    saved_query_ids = {
        str(view_id)
        for view_id in DataWarehouseSavedQuery.objects.filter(team_id=team.pk, name__in=names).values_list(
            "id", flat=True
        )
    } | {str(saved_query_id)}
    completed = DataModelingJob.objects.filter(
        team_id=team.pk,
        saved_query_id__in=saved_query_ids,
        status=DataModelingJobStatus.COMPLETED,
        engine=DataModelingJobEngine.CLICKHOUSE,
    )
    # A run with no recorded mode predates incremental runs, so it rebuilt the whole copy.
    last_full_refresh = {
        str(view_id): latest
        for view_id, latest in completed.exclude(run_mode=DataModelingJobRunMode.INCREMENTAL)
        .values("saved_query_id")
        .annotate(latest=Max("created_at"))
        .values_list("saved_query_id", "latest")
    }
    since_full_refresh = Q()
    for view_id in saved_query_ids:
        latest = last_full_refresh.get(view_id)
        since_full_refresh |= Q(saved_query_id=view_id, **({"created_at__gte": latest} if latest else {}))
    recorded = completed.filter(since_full_refresh, read_scopes__isnull=False).values_list("read_scopes", flat=True)
    return frozenset(scope for scopes in recorded.distinct() if scopes is not None for scope in scopes)


@cache
def _builtin_table_paths() -> frozenset[str]:
    """Every dotted name a built-in table answers to (`events`, `posthog.events`, `system.dashboards`)."""
    from posthog.hogql.database.database import build_database_root_node  # noqa: PLC0415

    paths: set[str] = set()
    stack: list[tuple[str, Any]] = [("", build_database_root_node())]
    while stack:
        prefix, node = stack.pop()
        for name, child in (getattr(node, "children", None) or {}).items():
            path = f"{prefix}{name}"
            paths.add(path)
            stack.append((f"{path}.", child))
    return frozenset(paths)


@cache
def _builtin_posthog_table_keys() -> frozenset[str]:
    from posthog.hogql.database.database import build_database_root_node  # noqa: PLC0415

    return frozenset(name.lower() for name in build_database_root_node().children["posthog"].children)


@frozen
class _TableRow:
    pk: str
    name: str
    # The name a source prefixes it with, `source_type.prefix.table`; the stored name when it has none.
    queryable_name: str
    # The source's id when it is a direct-query source, whose tables link only to each other.
    direct_source_id: str | None


def _warehouse_table_rows(*conditions: Q) -> list[_TableRow]:
    """Warehouse tables that match, read as values so no model instance leaves their product."""
    from posthog.hogql.database.database import queryable_warehouse_table_name  # noqa: PLC0415

    from products.warehouse_sources.backend.facade.models import DataWarehouseTable  # noqa: PLC0415
    from products.warehouse_sources.backend.facade.types import ExternalDataSourceAccessMethod  # noqa: PLC0415

    rows: list[_TableRow] = []
    for pk, name, source_id, source_type, prefix, access_method in DataWarehouseTable.objects.filter(
        *conditions
    ).values_list(
        "pk",
        "name",
        "external_data_source_id",
        "external_data_source__source_type",
        "external_data_source__prefix",
        "external_data_source__access_method",
    ):
        queryable = (
            name
            if source_id is None
            else queryable_warehouse_table_name(
                name, source_id=source_id, source_type=source_type, prefix=prefix, access_method=access_method
            )
        )
        direct = source_id is not None and access_method == ExternalDataSourceAccessMethod.DIRECT
        rows.append(
            _TableRow(
                pk=str(pk), name=name, queryable_name=queryable, direct_source_id=str(source_id) if direct else None
            )
        )
    return rows


def _reads_a_name_that_resolves_to_nothing(
    read_names: Collection[str], catalog: _WarehouseCatalog, team: Team, fresh_as_of: datetime
) -> bool:
    """True when the definition reads a name that is no saved view, built-in table or warehouse table now, or only
    a warehouse table created after `fresh_as_of`, which is not what the copy read under that name.

    Also true for a materialized view's backing table read by name: a renamed view leaves it queryable under the
    old name, and its rows came from a definition this walk never sees.
    """
    from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415
    from products.warehouse_sources.backend.facade.models import DataWarehouseTable  # noqa: PLC0415

    builtin = _builtin_table_paths()
    table_names: set[str] = set()
    for name in read_names:
        if name in catalog.view_queries or name in builtin:
            continue
        if not catalog.has_table({name}):
            return True
        table_names.add(name)
    if not table_names:
        return False
    if DataWarehouseTable.objects.filter(
        team_id=team.pk,
        name__in=table_names,
        id__in=DataWarehouseSavedQuery.objects.filter(team_id=team.pk, table_id__isnull=False).values("table_id"),
    ).exists():
        return True
    for table in _warehouse_table_rows(Q(team_id=team.pk, created_at__gt=fresh_as_of), ~Q(deleted=True)):
        if {table.name, table.queryable_name} & table_names:
            return True
    return False


@frozen
class _FullBuild:
    started_at: datetime
    finished_at: datetime


def _full_clickhouse_builds(saved_query_ids: Collection[str], team: Team) -> dict[str, list[_FullBuild]]:
    """Each view's completed full ClickHouse builds, newest finish first.

    An incremental run keeps the rows outside its window, and other engines build their own copy, so neither counts.
    """
    from products.data_modeling.backend.facade.models import (  # noqa: PLC0415
        DataModelingJob,
        DataModelingJobEngine,
        DataModelingJobRunMode,
        DataModelingJobStatus,
    )

    builds: dict[str, list[_FullBuild]] = defaultdict(list)
    for saved_query_id, started_at, finished_at in (
        DataModelingJob.objects.filter(
            team_id=team.pk,
            saved_query_id__in=list(saved_query_ids),
            status=DataModelingJobStatus.COMPLETED,
            engine=DataModelingJobEngine.CLICKHOUSE,
        )
        .exclude(run_mode=DataModelingJobRunMode.INCREMENTAL)
        .order_by("-last_run_at")
        .values_list("saved_query_id", "created_at", "last_run_at")
    ):
        builds[str(saved_query_id)].append(_FullBuild(started_at=started_at, finished_at=finished_at))
    return builds


def _copy_built_at(
    builds: Sequence[_FullBuild], has_jobs: bool, last_run_at: datetime | None, before: datetime | None = None
) -> datetime | None:
    """When the view's ClickHouse copy that existed at `before` (or now) was built, the point its rows are as fresh as.

    A build finished by `before` is the copy that existed then; one still running had not replaced it yet.
    """
    for build in builds:
        if before is None or build.finished_at <= before:
            return build.started_at
    if builds or has_jobs:
        return None
    # Views built before jobs were recorded only have the view's own timestamp. Once jobs exist,
    # `last_run_at` may come from another engine's run, which left this copy as it was.
    if before is not None and last_run_at is not None and last_run_at > before:
        return None
    return last_run_at


def _saved_query_definition(saved_query_id: str, team_id: int) -> str | None:
    from products.data_modeling.backend.facade.api import get_saved_query_sql  # noqa: PLC0415

    return get_saved_query_sql(team_id, saved_query_id)


def _name_key(name: str) -> str:
    """Names match on their last segment, case-insensitively, so every queryable form of a table matches."""
    return name.rsplit(".", 1)[-1].lower()


@frozen
class VirtualFieldGraph:
    """A team's warehouse joins, reading saved expressions, saved views and linked table groups, keyed by `_name_key`.

    Loaded once per query and shared by every materialized view it reads.
    """

    joins: Mapping[str, frozenset[str]]
    reading_expressions: frozenset[str]
    # (name, query, deleted). Deleted views stay in: the staleness check reads when they went.
    views: tuple[tuple[str, object, bool], ...]
    # Tables, and namespaced views, that foreign-key lazy fields link to each other.
    linked_groups: tuple[frozenset[str], ...]


@frozen
class _VirtualFieldWalk:
    # The exact names the definitions read, CTEs excluded.
    read_names: frozenset[str]
    # Saved views reached through a join or a foreign key rather than by name.
    reached_views: frozenset[str]


def _expression_reads_tables(node: ast.AST) -> bool:
    return _has_subquery(node) or _has_query_tag(node) or _has_expanding_call(node)


def _has_expanding_call(node: ast.AST) -> bool:
    """True when the resolver expands a call in the tree into a stored action's, insight's or cohort's HogQL."""
    # Deferred to break the query_runner -> this module -> hogql import cycle.
    from posthog.hogql.metadata import ExpandingCallFinder  # noqa: PLC0415

    finder = ExpandingCallFinder()
    finder.visit(node)
    return finder.found


def _load_virtual_field_graph(team: Team) -> VirtualFieldGraph:
    from posthog.hogql.errors import BaseHogQLError  # noqa: PLC0415
    from posthog.hogql.parser import parse_expr  # noqa: PLC0415

    from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415
    from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin  # noqa: PLC0415

    def selects(expression: str) -> bool:
        try:
            return _expression_reads_tables(parse_expr(expression))
        except BaseHogQLError:
            return True

    joins: dict[str, set[str]] = defaultdict(set)
    reading: set[str] = set()
    for source, target, source_key, target_key in (
        DataWarehouseJoin.objects.filter(team_id=team.pk)
        .exclude(deleted=True)
        .values_list("source_table_name", "joining_table_name", "source_table_key", "joining_table_key")
    ):
        joins[_name_key(source)].add(_name_key(target))
        # Join keys are HogQL expressions too, evaluated whenever the joined field is read.
        if selects(source_key) or selects(target_key):
            reading.add(_name_key(source))
    for table_name, expression in (
        DataWarehouseExpression.objects.for_team(team.parent_team_id or team.pk, canonical=True)
        .exclude(deleted=True)
        .values_list("table_name", "expression")
    ):
        if selects(expression):
            reading.add(_name_key(table_name))
    # Soft deletion moves the name to `deleted_name`.
    views = tuple(
        (deleted_name if deleted and deleted_name else name, query, bool(deleted))
        for name, query, deleted, deleted_name in DataWarehouseSavedQuery.objects.filter(team_id=team.pk).values_list(
            "name", "query", "deleted", "deleted_name"
        )
    )
    groups: dict[str, set[str]] = defaultdict(set)
    # Deleted tables stay in: a copy built before the delete read through their links.
    for table in _warehouse_table_rows(Q(team_id=team.pk)):
        # A synced table is queryable under its stored and its dotted name, and joins attach under either.
        # Foreign keys link tables that share a queryable namespace, even across sources.
        dotted = table.queryable_name
        if table.direct_source_id is not None:
            group = f"source:{table.direct_source_id}"
        elif "." in dotted:
            group = dotted.rsplit(".", 1)[0]
        else:
            group = f"table:{table.pk}"
        groups[group] |= {_name_key(table.name), _name_key(dotted)}
    # Inferred foreign keys can target a saved view whose name shares a table's namespace.
    for name, _query, _deleted in views:
        if "." in name:
            groups[name.rsplit(".", 1)[0].lower()].add(_name_key(name))
    return VirtualFieldGraph(
        joins={source: frozenset(targets) for source, targets in joins.items()},
        reading_expressions=frozenset(reading),
        views=views,
        linked_groups=tuple(frozenset(group) for group in groups.values()),
    )


def _walk_virtual_fields(
    definitions: Sequence[str], catalog: _WarehouseCatalog, gated_tables: frozenset[str], team: Team
) -> _VirtualFieldWalk | None:
    """What the definitions read by name, or None when they may read a table through a field their text doesn't name.

    Warehouse joins and saved expressions add fields to a table. A join reaches its target, and that target's own
    joins, by no name; an expression with a subquery, query tag or expanding call reads whatever it selects.
    """
    from posthog.hogql.errors import BaseHogQLError  # noqa: PLC0415
    from posthog.hogql.metadata import TableCollector  # noqa: PLC0415
    from posthog.hogql.parser import parse_select  # noqa: PLC0415

    read_names: set[str] = set()
    for definition in definitions:
        collector = TableCollector()
        try:
            parsed = parse_select(definition)
        except BaseHogQLError:
            return None
        if _has_expanding_call(parsed):
            return None
        collector.visit(parsed)
        # CTE names are collected without their scope, so one named after a real table may hide a read of that
        # table elsewhere in the query. Only a name nothing else answers to is dropped.
        pure_ctes = {
            name
            for name in collector.ctes
            if name not in _builtin_table_paths() and name not in catalog.view_queries and not catalog.has_table({name})
        }
        read_names |= collector.table_names - pure_ctes
    if catalog.virtual_fields.graph is None:
        catalog.virtual_fields.graph = _load_virtual_field_graph(team)
    graph = catalog.virtual_fields.graph
    walk = _VirtualFieldWalk(read_names=frozenset(read_names), reached_views=frozenset())
    namespaced_views = any("." in name for name, _query, _deleted in graph.views)
    if not graph.joins and not graph.reading_expressions and not namespaced_views:
        return walk

    linked: dict[str, set[str]] = defaultdict(set)
    for group in graph.linked_groups:
        for name in group:
            linked[name] |= group
    gated = {_name_key(name) for name in gated_tables}
    # Built-in tables reach each other through lazy fields such as `events.person`, so a join stored on one
    # is reachable from all of them.
    builtin = _builtin_posthog_table_keys()
    view_keys = {_name_key(name) for name, _query, _deleted in graph.views}
    reached: set[str] = set()
    joined: set[str] = set()
    frontier = [_name_key(name) for name in read_names]
    while frontier:
        name = frontier.pop()
        if name in reached:
            continue
        reached.add(name)
        if name in builtin:
            frontier.extend(builtin - reached)
        frontier.extend(linked.get(name, set()) - reached)
        joined |= linked.get(name, set()) & view_keys - {name}
        if name in graph.reading_expressions:
            return None
        for target in graph.joins.get(name, ()):
            if target in gated:
                return None
            joined.add(target)
            frontier.append(target)
    if not joined:
        return walk
    live_views = [(name, query) for name, query, deleted in graph.views if not deleted]
    known = (
        linked.keys()
        | {_name_key(name) for name, _query in live_views}
        | {_name_key(path) for path in _builtin_table_paths()}
    )
    if joined - known:
        # A join to a view renamed or deleted since the build still names what the copy read through it.
        return None
    # A joined view can read a gated table itself, so it fails closed unless the name walk read that definition.
    walked_queries = [catalog.view_queries.get(name) for name in catalog.walked_views]
    if any(_name_key(name) in joined and query not in walked_queries for name, query in live_views):
        return None
    reached_views = frozenset(name for name, _query, _deleted in graph.views if _name_key(name) in joined)
    return _VirtualFieldWalk(read_names=walk.read_names, reached_views=reached_views)


def _virtual_fields_changed_since(built_at: datetime, team: Team) -> bool:
    """True when a warehouse join or saved expression was changed or removed, or a table renamed, after `built_at`.

    A build reads the joins and expressions that existed then, which a later walk can no longer see.
    The join API hard deletes, so its activity log is the only record that a join is gone.
    """
    from posthog.models.activity_logging.activity_log import ActivityLog  # noqa: PLC0415

    from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin  # noqa: PLC0415

    if (
        ActivityLog.objects.filter(
            # Saved expressions are stored, and logged, on the project's root team.
            team_id__in={team.pk, team.parent_team_id or team.pk},
            scope__in=["DataWarehouseJoin", "DataWarehouseExpression"],
            created_at__gt=built_at,
        )
        .exclude(activity="created")
        .exists()
    ):
        return True
    # A renamed table drops out of the name graph while the copy still holds what was read through it.
    if ActivityLog.objects.filter(
        team_id=team.pk,
        scope="DataWarehouseTable",
        created_at__gt=built_at,
        detail__contains={"changes": [{"field": "name"}]},
    ).exists():
        return True
    if DataWarehouseJoin.objects.filter(team_id=team.pk, deleted_at__gt=built_at).exists():
        return True
    return (
        DataWarehouseExpression.objects.for_team(team.parent_team_id or team.pk, canonical=True)
        .filter(deleted_at__gt=built_at)
        .exists()
    )


def _copy_fresh_as_of(saved_query_id: str, view_names: Collection[str], team: Team) -> datetime | None:
    """The time up to which nothing the view's copy read through has changed, or None when the copy is stale.

    A copy built from another view's copy holds what that copy held at the time, which may predate the upstream's
    current definition, and so on down the chain. So the bound is the oldest copy any build in the chain read: each
    materialized upstream's last full build before the bound, repeated until it stops moving. Every view, join and
    expression the definition reaches must be unchanged since then.

    An incremental view is dated by its last full refresh, which scheduled runs never repeat, so a change since then
    keeps it gated until someone forces a full refresh.
    """
    from posthog.models.activity_logging.activity_log import ActivityLog  # noqa: PLC0415

    from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery  # noqa: PLC0415

    root = (
        DataWarehouseSavedQuery.objects.filter(team_id=team.pk, id=saved_query_id)
        .values_list("query_updated_at", "last_run_at")
        .first()
    )
    if root is None:
        return None
    query_updated_at, last_run_at = root
    names = {name.removeprefix("models.") for name in view_names} | set(view_names)
    # Soft deletion moves the name to `deleted_name`.
    upstream = list(
        DataWarehouseSavedQuery.objects.filter(Q(name__in=names) | Q(deleted_name__in=names), team_id=team.pk)
        .exclude(id=saved_query_id)
        .values_list("id", "is_materialized", "last_run_at", "created_at", "query_updated_at", "deleted_at")
    )
    upstream_ids = [str(row[0]) for row in upstream]
    with_jobs = {
        str(job_view_id)
        for job_view_id in DataModelingJob.objects.filter(
            team_id=team.pk, saved_query_id__in=[saved_query_id, *upstream_ids]
        )
        .values_list("saved_query_id", flat=True)
        .distinct()
    }
    # Reverting materialization clears the flag and `last_run_at`, but a copy built from the old copy still holds
    # what it held, so a view counts while any build of it is on record.
    materialized = {
        str(upstream_id): upstream_last_run_at
        for upstream_id, is_materialized, upstream_last_run_at, *_ in upstream
        if is_materialized or upstream_last_run_at is not None or str(upstream_id) in with_jobs
    }
    builds = _full_clickhouse_builds({saved_query_id, *materialized}, team)
    built_at = _copy_built_at(builds.get(saved_query_id, []), saved_query_id in with_jobs, last_run_at)
    if built_at is None:
        return None
    if query_updated_at is not None and query_updated_at > built_at:
        return None
    fresh_as_of = built_at
    while True:
        bound = fresh_as_of
        for upstream_id, upstream_last_run_at in materialized.items():
            upstream_built_at = _copy_built_at(
                builds.get(upstream_id, []), upstream_id in with_jobs, upstream_last_run_at, before=bound
            )
            if upstream_built_at is None:
                return None
            fresh_as_of = min(fresh_as_of, upstream_built_at)
        if fresh_as_of == bound:
            break
    if _virtual_fields_changed_since(fresh_as_of, team):
        return None
    if not names:
        return fresh_as_of
    # Deleted rows count too: a view removed after the build no longer shows what the copy read through it.
    for *_, created_at, upstream_updated_at, deleted_at in upstream:
        if any(
            changed is not None and changed > fresh_as_of for changed in (created_at, upstream_updated_at, deleted_at)
        ):
            return None
    # A rename moves no timestamp the check above reads, and can hand a read name to a different view.
    renamed = Q()
    for name in names:
        renamed |= Q(detail__contains={"changes": [{"field": "name", "before": name}]})
        renamed |= Q(detail__contains={"changes": [{"field": "name", "after": name}]})
    if ActivityLog.objects.filter(
        renamed, team_id=team.pk, scope="DataWarehouseSavedQuery", created_at__gt=fresh_as_of
    ).exists():
        return None
    return fresh_as_of
