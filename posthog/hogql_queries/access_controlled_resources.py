import json
import hashlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import field
from functools import reduce
from operator import or_
from typing import TYPE_CHECKING, Optional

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


@frozen
class _DefinitionScan:
    scopes: Optional[frozenset[str]]
    digest: Optional[str]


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
    # One entry once looked up. The list is shared with every catalog that `for_next_fingerprint` returns.
    definition_scans: list["_DefinitionScan"] = field(default_factory=list)

    def for_next_fingerprint(self) -> "_WarehouseCatalog":
        """A catalog that reuses these name lookups but walks views afresh. Walked views must not carry
        over: a later query that reads an already walked view would skip it and drop the scopes it reads
        from its cache key."""
        return _WarehouseCatalog(
            team_id=self.team_id,
            table_names=self.table_names,
            looked_up_table_names=self.looked_up_table_names,
            view_queries=self.view_queries,
            looked_up_names=self.looked_up_names,
            definition_scans=self.definition_scans,
        )

    def definitions_scan(self, *, expression_team_id: int) -> "_DefinitionScan":
        """What the definitions a query reaches without naming them add to its cache key.

        A saved expression is a field on a table, and a view link is a field that joins a table or a saved view. Neither
        shows in the query text. Either can read a saved view by name, so a team with any of them has every saved view
        read. A definition that may read cohort membership adds `cohort`. One that holds an insight selection or a query
        tag gives None, meaning every scope, as the selection does in a query. `expression_team_id` is the team whose
        expressions the HogQL database loads, which is the parent of a child team.
        """
        if not self.definition_scans:
            self.definition_scans.append(self._scan_definitions(expression_team_id))
        return self.definition_scans[0]

    def _scan_definitions(self, expression_team_id: int) -> "_DefinitionScan":
        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery  # noqa: PLC0415
        from products.data_tools.backend.facade.models import (  # noqa: PLC0415
            DataWarehouseExpression,
            DataWarehouseJoin,
        )

        active = Q(deleted=False) | Q(deleted__isnull=True)
        expression_texts = list(
            DataWarehouseExpression.objects.unscoped()
            .filter(active, team_id=expression_team_id)
            .values_list("expression", flat=True)
        )
        # A view link's keys and configuration hold HogQL expressions, so they are scanned with its target.
        joins = list(
            DataWarehouseJoin.objects.filter(active, team_id=self.team_id).values_list(
                "joining_table_name", "source_table_key", "joining_table_key", "configuration"
            )
        )
        if not expression_texts and not joins:
            return _DefinitionScan(scopes=frozenset(), digest=None)
        view_queries = list(
            DataWarehouseSavedQuery.objects.filter(active, team_id=self.team_id).values_list("query", flat=True)
        )
        # Only the string fields are scanned. The stored JSON around them can nest deep enough to overflow a recursive walk.
        join_texts = [
            text
            for target, source_key, joining_key, configuration in joins
            for text in (
                target,
                source_key,
                joining_key,
                *(configuration.values() if isinstance(configuration, dict) else ()),
            )
        ]
        view_texts = [query.get("query") for query in view_queries if isinstance(query, dict)]
        definitions = [text for text in (*expression_texts, *join_texts, *view_texts) if isinstance(text, str)]
        scopes: Optional[frozenset[str]]
        if _mentions_insight_selection(definitions) or _hogql_contains_insight_selection(definitions):
            scopes = None
        else:
            scopes = frozenset({"cohort"}) if _may_read_cohort_membership(definitions) else frozenset()
        # A definition that adds scopes also joins the cache key by content. Without it, an edit that drops the cohort
        # read gives the same key as before the edit, and a user denied the cohort is served the earlier result.
        digest = hashlib.sha256(json.dumps(sorted(definitions)).encode()).hexdigest() if scopes != frozenset() else None
        return _DefinitionScan(scopes=scopes, digest=digest)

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
    otherwise looks up the names it reads in Postgres again. Inside the block a name is looked up once.
    A nested block shares the outer block's lookups."""
    if _shared_catalogs.get() is not None:
        yield
        return
    token = _shared_catalogs.set({})
    try:
        yield
    finally:
        _shared_catalogs.reset(token)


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


def definitions_scan(team: "Team") -> _DefinitionScan:
    return _catalog_for_fingerprint(team.pk).definitions_scan(expression_team_id=team.parent_team_id or team.pk)


def queried_access_controlled_resources(
    query: BaseModel,
    team: "Team",
    *,
    bypassed_scopes: frozenset[str] = frozenset(),
    modifiers: HogQLQueryModifiers | None = None,
    _catalog: Optional[_WarehouseCatalog] = None,
    definitions: Optional[_DefinitionScan] = None,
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

    `definitions` is a scan the caller already made with `definitions_scan`, so the lookup does not run twice.

    `_catalog` carries the warehouse reads and the saved views already walked into nested calls. Each
    view is walked once per fingerprint: its scopes join the top-level result the first time, so a
    later path to it adds nothing, and views that reference each other end.

    A query that may read cohort membership also reads "cohort", because the membership guard drops the rows of
    cohorts the user can't read. A structured query that reads warehouse data counts too, because a saved view it
    names can read membership and only HogQL view references are walked. So does any query on a team whose saved
    expressions or view links may read membership.
    """
    effective_modifiers = modifiers if modifiers is not None else team.modifiers
    scopes = _queried_table_resources(
        query, team, bypassed_scopes=bypassed_scopes, modifiers=effective_modifiers, _catalog=_catalog
    )
    if scopes is not None and _catalog is None:
        definition_scopes = (definitions or definitions_scan(team)).scopes
        scopes = None if definition_scopes is None else {*scopes, *definition_scopes}
    if scopes is not None and _may_read_cohort_membership([query, effective_modifiers], team.test_account_filters):
        scopes = {*scopes, "cohort"}
    return scopes


def _mentions_insight_selection(value: object) -> bool:
    """Whether any string in a stored definition names `matchesInsight`, read the way `_may_read_cohort_membership` reads
    one."""
    if isinstance(value, str):
        return "matchesinsight" in value.replace("\\0", "").lower()
    if isinstance(value, (list, tuple)):
        return any(_mentions_insight_selection(item) for item in value)
    if isinstance(value, dict):
        return any(_mentions_insight_selection(item) for item in value.values())
    return False


def _may_read_cohort_membership(value: object, test_account_filters: object = None) -> bool:
    """Whether a query may read cohort membership. Any string value that mentions a cohort counts, so HogQL such as
    `IN COHORT`, `cohort()` or `cohort_people` counts in any expression field, and so does a cohort property filter or
    breakdown. A saved action counts because its steps can filter on a cohort. Field names are not read, because default fields such as
    `cohortLabelStartIndex` name no cohort."""
    if isinstance(value, BaseModel):
        value = value.__dict__
    if isinstance(value, str):
        # HogQL drops a `\0` escape from a quoted name, so `co\0hort` names `cohort`. Every other escape decodes to a
        # character that is not a letter.
        lowered = value.replace("\\0", "").lower()
        return "cohort" in lowered or "matchesaction" in lowered
    if isinstance(value, (list, tuple)):
        return any(_may_read_cohort_membership(item, test_account_filters) for item in value)
    if not isinstance(value, dict):
        return False
    if (value.get("filterTestAccounts") or value.get("filter_test_accounts")) and _may_read_cohort_membership(
        test_account_filters
    ):
        return True
    if (
        value.get("type") == "actions"
        or value.get("event_type") == "actions"
        or str(value.get("kind") or "").endswith("ActionsNode")
        or value.get("actionId") is not None
    ):
        return True
    return any(_may_read_cohort_membership(field, test_account_filters) for field in value.values())


def _queried_table_resources(
    query: BaseModel,
    team: "Team",
    *,
    bypassed_scopes: frozenset[str],
    modifiers: HogQLQueryModifiers | None,
    _catalog: Optional[_WarehouseCatalog],
) -> Optional[set[str]]:
    """The scopes of the access-controlled tables a query reads, with None when the query is malformed or unparseable."""

    # Deferred to break the query_runner -> this module -> hogql import cycle.
    from posthog.hogql.database.schema.system import access_controlled_system_tables  # noqa: PLC0415
    from posthog.hogql.errors import BaseHogQLError  # noqa: PLC0415
    from posthog.hogql.metadata import get_table_names  # noqa: PLC0415
    from posthog.hogql.parser import parse_expr, parse_select  # noqa: PLC0415
    from posthog.hogql.visitor import GetFieldsTraverser  # noqa: PLC0415

    catalog = _catalog or _catalog_for_fingerprint(team.pk)

    # The macro can read tables through encoded actor queries, actions, and cohorts. Until those
    # references are expanded here, conservatively partition on every access-control scope.
    if _contains_insight_selection([query, modifiers], team.test_account_filters):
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
            fields = [
                field for expression in expressions for field in GetFieldsTraverser(parse_expr(expression)).fields
            ]
        except BaseHogQLError:
            return None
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

        table_names = set(get_table_names(select))
        system_scopes = {f"system.{name}": scope for name, scope in access_controlled_system_tables().items()}
        scopes: set[str] = {system_scopes[name] for name in table_names if name in system_scopes}
        scopes_from_system_tables = set(scopes)

        # Cache partitioning runs before lazy joins resolve, so their resource scopes do not appear as table names yet.
        if "system.accounts" in table_names and any(
            any(str(segment) in _ACCOUNT_COMMUNICATION_LAZY_FIELDS for segment in field.chain)
            for field in GetFieldsTraverser(select).fields
        ):
            scopes.add("ticket")

        for name in table_names:
            scopes |= _TRANSITIVE_SYSTEM_TABLE_SCOPES.get(name, frozenset())

        # The catalog-enriched information_schema tables aren't PostgresTables, so they're absent from
        # `access_controlled_system_tables()`; gate them explicitly on `data_catalog` read access.
        if table_names & _DATA_CATALOG_INFORMATION_SCHEMA_TABLES:
            scopes.add("data_catalog")
            # Their row visibility also depends on per-object warehouse denials (`_catalog_table_visible`
            # and referenced-table filtering hide rows for sources/views the caller can't see), so
            # partition on warehouse access too. Without this, two `data_catalog` users with different
            # source grants share a cache key and the denied one is served the allowed one's certification
            # notes / proposal evidence on a hit. The specific denied object IDs fold into the key via
            # AnalyticsQueryRunner._get_object_access_restrictions.
            scopes.add("warehouse_table")
            scopes.add("warehouse_view")

        # The data-quality information_schema tables are gated on warehouse read access, and their
        # rows are hidden per the caller's warehouse-object denials (the loaders drop a
        # check/run/health row whose subject table or view the caller can't see). Without this, two
        # users with different warehouse grants share a cache key and the denied one is served the
        # allowed one's check configs and run counts on a hit. The specific denied object IDs fold
        # into the key via AnalyticsQueryRunner._get_object_access_restrictions.
        if table_names & _DATA_QUALITY_INFORMATION_SCHEMA_TABLES:
            scopes.add("data_catalog")
            scopes.add("warehouse_table")
            scopes.add("warehouse_view")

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
        non_system_names = table_names - set(system_scopes)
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

    # Structured queries can reference warehouse tables without a HogQLQuery in their tree. A saved view
    # named there is not walked, and its definition can read cohort membership.
    scopes = (
        (_with_fallback_parents({"warehouse_table", "warehouse_view"}, bypassed_scopes) - bypassed_scopes) | {"cohort"}
        if _references_data_warehouse(query)
        else set()
    )
    for nested_query in _nested_hogql_queries(query):
        nested_scopes = _queried_table_resources(
            nested_query, team, bypassed_scopes=bypassed_scopes, modifiers=modifiers, _catalog=_catalog
        )
        if nested_scopes is None:
            return None
        scopes |= nested_scopes
    return scopes


def _nested_hogql_queries(value: object) -> Iterator[HogQLQuery]:
    """The HogQL queries a structured query holds, such as the source of an actors query."""
    if isinstance(value, HogQLQuery):
        yield value
    elif isinstance(value, BaseModel):
        for field_value in value.__dict__.values():
            yield from _nested_hogql_queries(field_value)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _nested_hogql_queries(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _nested_hogql_queries(item)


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


def _with_fallback_parents(scopes: set[str], bypassed_scopes: frozenset[str]) -> set[str]:
    """Add the parent of every scope that resolves through one, since the parent's rules decide the
    child's access. A bypassed child's parent is not added: the principal never reaches its rules.

    Only RESOURCE_FALLBACK_MAP. RESOURCE_INHERITANCE_MAP substitutes the parent's access for the
    child's rather than adding rules of its own, so there is nothing extra to partition on.
    """
    return scopes | {
        parent for child, parent in RESOURCE_FALLBACK_MAP.items() if child in scopes and child not in bypassed_scopes
    }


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
