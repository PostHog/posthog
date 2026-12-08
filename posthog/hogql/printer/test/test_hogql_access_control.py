from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Literal, cast

from posthog.test.base import BaseTest
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import HogQLQuery, HogQLQueryModifiers, PersonsOnEventsMode

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database, system_table_denials
from posthog.hogql.database.models import SavedQuery
from posthog.hogql.database.s3_table import S3Table
from posthog.hogql.database.schema.system import SystemTables
from posthog.hogql.errors import QueryError, TableAccessDeniedError
from posthog.hogql.printer import prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.printer.access_control import build_access_control_guard

from posthog.dataclasses import frozen
from posthog.hogql_queries.query_runner import get_query_runner
from posthog.models import OrganizationMembership, User
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.shared_link_user import SharedLinkUser
from posthog.synthetic_user import SyntheticUser

if TYPE_CHECKING:
    from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

# A subquery-local CTE named after the trace table the outer query reads.
_CTE_SHADOWED_TRACE_READ = (
    "SELECT name FROM posthog.trace_spans UNION ALL SELECT name FROM "
    "(WITH `posthog.trace_spans` AS (SELECT '' AS name) SELECT name FROM `posthog.trace_spans`)"
)

_TAG_TRACE_READ = "SELECT name FROM <HogQLQuery query='SELECT name FROM posthog.trace_spans' />"
_SCALAR_TAG_TRACE_READ = "SELECT <HogQLQuery query='SELECT any(name) FROM posthog.trace_spans' /> AS name"


@frozen
class _GateCase:
    name: str
    view_sql: str
    denied: bool
    access_level: str = "none"
    # The product whose access level `access_level` sets.
    resource: str = "tracing"
    # The view's definition was edited after its copy was built.
    edited_after_build: bool = False
    # (source table, joined table) warehouse joins.
    joins: tuple[tuple[str, str], ...] = ()
    # A saved expression on `events`.
    events_expression: str | None = None
    # The joins were deleted and the expression rewritten after the build.
    changed_after_build: bool = False
    rebuilt_on_managed_warehouse: bool = False
    # The name the reader queries: the view, or its backing table.
    read_name: str = "slow_spans"
    # A non-materialized `spans_src` view reading spans, left as it is or soft-deleted after the build.
    upstream: Literal["none", "plain", "soft_deleted"] = "none"
    refreshed_incrementally_after_change: bool = False
    # The scopes a reader who is let through records. Defaults to `tracing` when the view names a trace table.
    recorded: frozenset[str] | None = None
    recorded_includes: str | None = None


_EVENTS = "SELECT event AS name FROM events"
_SHOP_ORDERS = "SELECT id AS name FROM postgres.shop.orders"
_TRACE_SUBQUERY = "(SELECT any(name) FROM posthog.trace_spans)"

_GATE_CASES = [
    _GateCase(name="tracing_none", view_sql="SELECT name FROM posthog.trace_spans", denied=True),
    _GateCase(
        name="tracing_viewer", view_sql="SELECT name FROM posthog.trace_spans", denied=False, access_level="viewer"
    ),
    _GateCase(name="cte_shadows_trace_table", view_sql=_CTE_SHADOWED_TRACE_READ, denied=True),
    _GateCase(
        name="cte_over_events",
        view_sql="WITH base AS (SELECT event FROM events) SELECT event AS name FROM base",
        denied=False,
    ),
    _GateCase(
        name="cte_named_after_a_table_read_elsewhere",
        view_sql=(
            "SELECT events.event AS name FROM events "
            "CROSS JOIN (WITH events AS (SELECT 1 AS x) SELECT x FROM events) AS dummy"
        ),
        denied=True,
        joins=(("events", "posthog.trace_spans"),),
    ),
    _GateCase(name="edited_after_build", view_sql="SELECT '' AS name", denied=True, edited_after_build=True),
    _GateCase(name="unedited_without_trace_read", view_sql="SELECT '' AS name", denied=False),
    _GateCase(name="trace_read_in_a_query_tag", view_sql=_TAG_TRACE_READ, denied=True),
    _GateCase(name="root_logs_table_read", view_sql="SELECT * FROM logs", denied=True, resource="logs"),
    _GateCase(
        name="root_logs_table_read_by_a_logs_viewer",
        view_sql="SELECT * FROM logs",
        denied=False,
        access_level="viewer",
        resource="logs",
        recorded=frozenset({"logs"}),
    ),
    _GateCase(name="trace_read_in_a_scalar_query_tag", view_sql=_SCALAR_TAG_TRACE_READ, denied=True),
    _GateCase(
        name="trace_read_through_a_warehouse_join",
        view_sql=_EVENTS,
        denied=True,
        joins=(("events", "posthog.trace_spans"),),
    ),
    _GateCase(
        name="root_logs_read_through_a_warehouse_join",
        view_sql=_EVENTS,
        denied=True,
        resource="logs",
        joins=(("events", "logs"),),
    ),
    _GateCase(
        name="join_source_stored_in_another_form",
        view_sql="SELECT event AS name FROM posthog.events",
        denied=True,
        joins=(("events", "posthog.trace_spans"),),
    ),
    _GateCase(
        name="trace_read_through_chained_joins",
        view_sql=_EVENTS,
        denied=True,
        joins=(("events", "span_links"), ("span_links", "posthog.trace_spans")),
    ),
    _GateCase(
        name="join_cycle_without_trace_read",
        view_sql=_EVENTS,
        denied=False,
        joins=(("events", "sessions"), ("sessions", "events")),
    ),
    _GateCase(
        name="trace_read_in_a_saved_expression", view_sql=_EVENTS, denied=True, events_expression=_TRACE_SUBQUERY
    ),
    _GateCase(
        name="trace_read_through_a_join_inherited_from_persons",
        view_sql=_EVENTS,
        denied=True,
        joins=(("persons", "posthog.trace_spans"),),
    ),
    _GateCase(name="trace_read_in_a_join_key", view_sql=_EVENTS, denied=True, joins=(("events", "persons"),)),
    _GateCase(
        name="action_match_in_a_saved_expression", view_sql=_EVENTS, denied=True, events_expression="matchesAction(1)"
    ),
    _GateCase(name="cohort_match_in_the_definition", view_sql=f"{_EVENTS} WHERE person_id IN COHORT 1", denied=True),
    _GateCase(name="action_match_in_the_definition", view_sql=f"{_EVENTS} WHERE matchesAction(1)", denied=True),
    _GateCase(
        name="display_tag_in_a_saved_expression",
        view_sql=_EVENTS,
        denied=False,
        events_expression="<a href='https://example.com'>link</a>",
    ),
    _GateCase(
        name="trace_read_through_a_joined_view_sharing_a_read_table_name",
        view_sql="SELECT event AS name FROM posthog.events",
        denied=True,
        joins=(("posthog.events", "models.events"),),
    ),
    _GateCase(
        name="trace_read_through_a_foreign_key_to_a_joined_table",
        view_sql=_SHOP_ORDERS,
        denied=True,
        joins=(("postgres.shop.customers", "posthog.trace_spans"),),
    ),
    _GateCase(
        name="trace_read_through_a_join_to_a_renamed_view",
        view_sql=_EVENTS,
        denied=True,
        joins=(("events", "renamed_away"),),
    ),
    _GateCase(
        name="trace_read_through_a_foreign_key_to_a_deleted_table",
        view_sql=_SHOP_ORDERS,
        denied=True,
        joins=(("postgres.shop.archived_customers", "posthog.trace_spans"),),
    ),
    _GateCase(
        name="trace_read_through_a_foreign_key_to_a_saved_view",
        view_sql=_SHOP_ORDERS,
        denied=True,
        joins=(("postgres.shop.unread", "models.postgres.shop.customers"),),
    ),
    _GateCase(
        name="join_deleted_after_build",
        view_sql=_EVENTS,
        denied=True,
        joins=(("events", "posthog.trace_spans"),),
        changed_after_build=True,
    ),
    _GateCase(
        name="expression_edited_after_build",
        view_sql=_EVENTS,
        denied=True,
        events_expression=_TRACE_SUBQUERY,
        changed_after_build=True,
    ),
    _GateCase(
        name="expression_edited_then_refreshed_incrementally",
        view_sql=_EVENTS,
        denied=True,
        events_expression=_TRACE_SUBQUERY,
        changed_after_build=True,
        refreshed_incrementally_after_change=True,
    ),
    _GateCase(
        name="edited_then_built_only_on_managed_warehouse",
        view_sql="SELECT '' AS name",
        denied=True,
        edited_after_build=True,
        rebuilt_on_managed_warehouse=True,
    ),
    _GateCase(
        name="backing_table_read_by_its_own_name",
        view_sql="SELECT name FROM posthog.trace_spans",
        denied=True,
        read_name="slow_spans_backing",
    ),
    _GateCase(
        name="trace_read_through_a_nested_view", view_sql="SELECT name FROM spans_src", denied=True, upstream="plain"
    ),
    _GateCase(
        name="nested_view_read_by_a_tracing_viewer",
        view_sql="SELECT name FROM spans_src",
        denied=False,
        access_level="viewer",
        upstream="plain",
        recorded=frozenset({"tracing"}),
    ),
    _GateCase(
        name="upstream_soft_deleted_after_build",
        view_sql="SELECT name FROM spans_src",
        denied=True,
        upstream="soft_deleted",
    ),
    _GateCase(
        name="system_table_none",
        view_sql="SELECT id AS name FROM system.support_tickets",
        resource="ticket",
        denied=True,
    ),
    _GateCase(
        name="system_table_viewer",
        view_sql="SELECT id AS name FROM system.support_tickets",
        resource="ticket",
        access_level="viewer",
        denied=False,
        recorded=frozenset(
            {"system.support_tickets", "system._account_email_threads", "system._account_email_thread_links"}
        ),
    ),
    _GateCase(
        name="system_table_edited_after_build",
        view_sql="SELECT '' AS name",
        resource="ticket",
        edited_after_build=True,
        denied=True,
    ),
    _GateCase(
        name="system_table_inside_a_query_tag",
        view_sql="SELECT name FROM <HogQLQuery query='SELECT id AS name FROM `system`.support_tickets' />",
        resource="ticket",
        denied=True,
    ),
    _GateCase(
        name="system_table_filtered_by_another_resource",
        view_sql="SELECT subject AS name FROM system._account_email_threads",
        resource="customer_analytics",
        denied=True,
    ),
    _GateCase(
        name="system_table_through_a_lazy_field",
        view_sql="SELECT name, support_tickets FROM system.accounts",
        resource="ticket",
        access_level="viewer",
        denied=False,
        recorded_includes="system.support_tickets",
    ),
    *[
        _GateCase(name=name, view_sql=_EVENTS, resource="ticket", joins=joins, denied=True)
        for name, joins in [
            ("system_table_read_through_a_warehouse_join", (("events", "system.support_tickets"),)),
            (
                "system_table_read_through_two_warehouse_joins",
                (("events", "plain_hop"), ("plain_hop", "system.support_tickets")),
            ),
            ("system_table_read_through_a_join_mirrored_from_persons", (("persons", "system.support_tickets"),)),
        ]
    ],
]


class _Upstream(Enum):
    # The upstream copy was built 20 minutes before this one and nothing else happened.
    PLAIN = "plain"
    # This copy read the stale upstream copy, and the upstream was fully rebuilt only afterwards.
    REBUILT_AFTER = "rebuilt_after"
    # The upstream copy is current, but a view it reads was edited after that copy was built.
    READS_AN_EDITED_VIEW = "reads_an_edited_view"
    # A table created under the old name after the build is not what the copy read.
    REPLACED_BY_A_TABLE = "replaced_by_a_table"
    # The upstream's rebuild started after its edit but finished only after this copy was built from the older copy.
    REBUILD_IN_FLIGHT = "rebuild_in_flight"
    # A different view was renamed onto the name this copy read.
    RENAMED_ONTO_READ_NAME = "renamed_onto_read_name"
    # The upstream was dematerialized after this copy read its stale copy, which clears its flag and run time.
    DEMATERIALIZED = "dematerialized"
    # This copy read the upstream's backing table by name, as a renamed view leaves it queryable under the old one.
    READS_THE_BACKING_TABLE = "reads_the_backing_table"


@frozen
class _UpstreamCase:
    name: str
    view_sql: str
    # When the upstream's definition was last edited, in minutes from this copy's build.
    upstream_edited_minutes: int
    denied: bool
    scenario: _Upstream = _Upstream.PLAIN


_SPANS_SRC = "SELECT name FROM spans_src"
_OLD_SPANS_SRC = "SELECT name FROM old_spans_src"

_UPSTREAM_CASES = [
    _UpstreamCase(name="stale_upstream_copy", view_sql=_SPANS_SRC, upstream_edited_minutes=-10, denied=True),
    _UpstreamCase(name="fresh_upstream_copy", view_sql=_SPANS_SRC, upstream_edited_minutes=-30, denied=False),
    # The upstream view was renamed after this copy's build, so the name it read resolves to nothing.
    _UpstreamCase(name="renamed_upstream_view", view_sql=_OLD_SPANS_SRC, upstream_edited_minutes=-30, denied=True),
    _UpstreamCase(
        name="upstream_rebuilt_after_this_copy",
        view_sql=_SPANS_SRC,
        upstream_edited_minutes=-10,
        denied=True,
        scenario=_Upstream.REBUILT_AFTER,
    ),
    _UpstreamCase(
        name="view_under_the_upstream_edited",
        view_sql=_SPANS_SRC,
        upstream_edited_minutes=-30,
        denied=True,
        scenario=_Upstream.READS_AN_EDITED_VIEW,
    ),
    _UpstreamCase(
        name="renamed_upstream_view_replaced_by_a_table",
        view_sql=_OLD_SPANS_SRC,
        upstream_edited_minutes=-30,
        denied=True,
        scenario=_Upstream.REPLACED_BY_A_TABLE,
    ),
    _UpstreamCase(
        name="upstream_rebuild_in_flight",
        view_sql=_SPANS_SRC,
        upstream_edited_minutes=-10,
        denied=True,
        scenario=_Upstream.REBUILD_IN_FLIGHT,
    ),
    _UpstreamCase(
        name="view_renamed_onto_the_read_name",
        view_sql=_SPANS_SRC,
        upstream_edited_minutes=-30,
        denied=True,
        scenario=_Upstream.RENAMED_ONTO_READ_NAME,
    ),
    _UpstreamCase(
        name="upstream_backing_table_read_by_name",
        view_sql="SELECT name FROM spans_src_backing",
        upstream_edited_minutes=-30,
        denied=True,
        scenario=_Upstream.READS_THE_BACKING_TABLE,
    ),
    _UpstreamCase(
        name="upstream_dematerialized",
        view_sql=_SPANS_SRC,
        upstream_edited_minutes=-10,
        denied=True,
        scenario=_Upstream.DEMATERIALIZED,
    ),
]


class TestAccessControlSystemTables(BaseTest):
    """Test resource-level access control for system tables."""

    def test_org_admin_gets_all_system_tables(self):
        """Org admins should have access to all system tables."""
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

        database = Database.create_for(team=self.team, user=self.user)

        system_node = database.tables.children.get("system")
        assert system_node is not None
        fresh_system = SystemTables()
        for table_name in fresh_system.children:
            assert table_name in system_node.children, f"{table_name} missing for admin"

    def test_regular_user_with_full_access_gets_all_tables(self):
        """Regular users with default full access should see all tables."""
        # Default setup - user has no restrictions
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        database = Database.create_for(team=self.team, user=self.user)

        # System tables should still be available with default access
        system_node = database.tables.children.get("system")
        assert system_node is not None

    def test_database_without_user_denies_scoped_tables(self):
        """Without user context, scoped tables should be removed and denied (fail-closed)."""
        database = Database.create_for(team=self.team, user=None)

        system_node = database.tables.children.get("system")
        assert system_node is not None
        # Scoped tables removed from schema
        assert "activity_logs" not in system_node.children
        assert "dashboards" not in system_node.children
        assert "insights" not in system_node.children
        assert "experiments" not in system_node.children
        assert "feature_flags" not in system_node.children
        assert "surveys" not in system_node.children
        assert "annotations" not in system_node.children
        assert "data_warehouse_sources" not in system_node.children
        assert "actions" not in system_node.children
        assert "hog_flows" not in system_node.children
        assert "notebooks" not in system_node.children
        assert "error_tracking_issues" not in system_node.children
        assert "support_tickets" not in system_node.children
        # But tracked in denied list for clear error messages
        assert "system.activity_logs" in database._denied_tables
        assert "system.dashboards" in database._denied_tables
        assert "system.insights" in database._denied_tables
        assert "system.experiments" in database._denied_tables
        assert "system.feature_flags" in database._denied_tables
        assert "system.surveys" in database._denied_tables
        assert "system.annotations" in database._denied_tables
        assert "system.data_warehouse_sources" in database._denied_tables
        assert "system.actions" in database._denied_tables
        assert "system.hog_flows" in database._denied_tables
        assert "system.notebooks" in database._denied_tables
        assert "system.error_tracking_issues" in database._denied_tables
        assert "system.support_tickets" in database._denied_tables
        # Unscoped tables remain
        assert "cohorts" in system_node.children
        assert "teams" in system_node.children

    def test_bypass_warehouse_access_control_still_applies_system_table_acl(self):
        """bypass_warehouse_access_control only relaxes warehouse tables/views; scoped system tables
        still fail closed without a user."""
        database = Database.create_for(team=self.team, user=None, bypass_warehouse_access_control=True)

        system_node = database.tables.children.get("system")
        assert system_node is not None
        # Scoped system tables stay denied despite the warehouse bypass.
        assert "dashboards" not in system_node.children
        assert "system.dashboards" in database._denied_tables
        # Unscoped tables remain.
        assert "cohorts" in system_node.children


class TestAccessControlGuard(BaseTest):
    """Test object-level access control guard generation."""

    def _get_dashboards_table(self, database: Database):
        from posthog.hogql.database.postgres_table import PostgresTable

        system_node = database.tables.children.get("system")
        assert system_node is not None
        dashboards_node = system_node.children.get("dashboards")
        assert dashboards_node is not None
        table = dashboards_node.get()
        assert isinstance(table, PostgresTable)
        return table

    def test_build_access_control_guard_returns_none_for_admin(self):
        """Org admins should not have an access control guard."""
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user)
        database = Database.create_for(team=self.team, user=self.user)
        context.database = database

        table = self._get_dashboards_table(database)
        table_type = ast.TableType(table=table)

        guard = build_access_control_guard(table, table_type, context)
        assert guard is None

    def test_build_access_control_guard_returns_none_without_user(self):
        """Without user context, no guard should be generated."""
        from posthog.hogql.database.schema.system import dashboards

        context = HogQLContext(team_id=self.team.pk, team=self.team, user=None)
        database = Database.create_for(team=self.team, user=None)
        context.database = database

        table_type = ast.TableType(table=dashboards)

        guard = build_access_control_guard(dashboards, table_type, context)
        assert guard is None

    def test_blocked_ids_bind_as_single_sensitive_placeholder(self):
        """
        The deny list compiles to one ``%(..._sensitive)s`` placeholder bound to a list,
        not N per-ID placeholders. Mirrors ``JSONDropKeys`` in property-level AC.
        """
        from posthog.hogql.parser import parse_select

        from posthog.clickhouse.client.escape import substitute_params_for_display
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        for resource_id in ("dash-1", "dash-2", "dash-3"):
            AccessControl.objects.create(
                team=self.team,
                resource="dashboard",
                resource_id=resource_id,
                access_level="none",
            )

        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=self.user,
            enable_select_queries=True,
        )
        prepared = prepare_ast_for_printing(
            parse_select("SELECT id, name FROM system.dashboards"),
            context=context,
            dialect="clickhouse",
        )
        assert prepared is not None
        sql = print_prepared_ast(prepared, context=context, dialect="clickhouse")

        sensitive_keys = [k for k in context.values if k.endswith("_sensitive")]
        deny_keys = [k for k in sensitive_keys if isinstance(context.values[k], list)]
        assert len(deny_keys) == 1, f"expected exactly one sensitive list placeholder, got {sensitive_keys!r}"
        deny_key = deny_keys[0]
        assert context.values[deny_key] == ["dash-1", "dash-2", "dash-3"]
        assert f"notIn(toString(system__dashboards.id), %({deny_key})s)" in sql
        # No raw IDs leaked into the SQL template
        for raw in ("'dash-1'", "'dash-2'", "'dash-3'"):
            assert raw not in sql

        # And the display renderer scrubs them.
        rendered = substitute_params_for_display(sql, context.values)
        for raw in ("dash-1", "dash-2", "dash-3"):
            assert raw not in rendered
        assert "[HIDDEN]" in rendered

    def test_filtering_records_restricted_resource(self):
        # The guard silently drops rows in SQL; recording the resource is what lets the response warn
        # that results may be partial. Regression guard for the context recording.
        from posthog.hogql.parser import parse_select

        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        AccessControl.objects.create(team=self.team, resource="dashboard", resource_id="dash-1", access_level="none")

        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True)
        prepared = prepare_ast_for_printing(
            parse_select("SELECT id FROM system.dashboards"), context=context, dialect="clickhouse"
        )
        assert prepared is not None
        print_prepared_ast(prepared, context=context, dialect="clickhouse")

        assert context.access_control_restricted_resources == {"dashboard"}

    def test_no_warning_when_nothing_filtered(self):
        # Admins have no deny set, so no guard and no warning - otherwise every query would nag.
        from posthog.hogql.parser import parse_select

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True)
        prepared = prepare_ast_for_printing(
            parse_select("SELECT id FROM system.dashboards"), context=context, dialect="clickhouse"
        )
        assert prepared is not None
        print_prepared_ast(prepared, context=context, dialect="clickhouse")

        assert context.access_control_restricted_resources == set()

    @parameterized.expand(
        [
            (["insight"], "Results may exclude insights you don't have access to"),
            (["insight", "dashboard"], "Results may exclude dashboards and insights you don't have access to"),
            (
                ["insight", "dashboard", "notebook"],
                "Results may exclude dashboards, insights and notebooks you don't have access to",
            ),
        ]
    )
    def test_build_access_control_warning_message(self, resources, expected_message):
        # "may exclude", not "were excluded": the guard firing doesn't prove any row was actually
        # dropped — the user's blocked objects may not have matched the query.
        from posthog.hogql.printer.access_control import build_access_control_warning

        warning = build_access_control_warning(resources)
        assert warning is not None
        assert warning.type == "access_control"
        assert warning.resources == sorted(resources)
        assert warning.message == expected_message

    def test_build_access_control_warning_empty(self):
        from posthog.hogql.printer.access_control import build_access_control_warning

        assert build_access_control_warning(set()) is None

    def test_child_table_guard_filters_parent_fk_not_own_pk(self):
        # system.dashboard_tiles inherits the "dashboard" scope and sets access_control_id_field="dashboard_id".
        # Denying a dashboard must filter the tile rows on their dashboard_id FK, not the tile's own id -
        # otherwise a denied dashboard's tiles leak (the deny set holds dashboard ids, never tile ids).
        from posthog.hogql.parser import parse_select

        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        AccessControl.objects.create(team=self.team, resource="dashboard", resource_id="dash-99", access_level="none")

        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=self.user,
            enable_select_queries=True,
        )
        prepared = prepare_ast_for_printing(
            parse_select("SELECT id FROM system.dashboard_tiles"),
            context=context,
            dialect="clickhouse",
        )
        assert prepared is not None
        sql = print_prepared_ast(prepared, context=context, dialect="clickhouse")

        deny_keys = [k for k in context.values if k.endswith("_sensitive") and isinstance(context.values[k], list)]
        assert len(deny_keys) == 1
        deny_key = deny_keys[0]
        assert context.values[deny_key] == ["dash-99"]
        # The guard targets the parent FK, never the child's own primary key.
        assert f"notIn(toString(system__dashboard_tiles.dashboard_id), %({deny_key})s)" in sql
        assert "notIn(toString(system__dashboard_tiles.id)" not in sql

    def test_account_custom_property_values_guard_filters_account_fk(self):
        # The hidden EAV tables scope by a direct team guard, so the per-account deny set
        # must be declared on the table itself (account_id FK) - without it a member denied
        # an account could read its property values by selecting the hidden table directly.
        from posthog.hogql.parser import parse_select

        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        AccessControl.objects.create(team=self.team, resource="account", resource_id="acct-42", access_level="none")

        for table in ("_account_custom_property_values", "_account_custom_property_values_history"):
            context = HogQLContext(
                team_id=self.team.pk,
                team=self.team,
                user=self.user,
                enable_select_queries=True,
            )
            prepared = prepare_ast_for_printing(
                parse_select(f"SELECT id FROM system.{table}"),
                context=context,
                dialect="clickhouse",
            )
            assert prepared is not None
            sql = print_prepared_ast(prepared, context=context, dialect="clickhouse")
            deny_keys = [k for k in context.values if k.endswith("_sensitive") and isinstance(context.values[k], list)]
            assert len(deny_keys) == 1, table
            assert context.values[deny_keys[0]] == ["acct-42"], table
            assert f"notIn(toString(system__{table}.account_id), %({deny_keys[0]})s)" in sql, table


class TestRestParityForObjectGrants(BaseTest):
    """HogQL object-level filtering must resolve the same rows REST's
    `filter_queryset_by_access_level` does: resource-level "none" plus an object grant serves the
    granted objects (rather than denying the table), and a creator keeps their own objects."""

    def setUp(self):
        super().setUp()
        from posthog.constants import AvailableFeature

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        self.membership.level = OrganizationMembership.Level.MEMBER
        self.membership.save()

    def _ac(self, **kwargs):
        from products.access_control.backend.models.access_control import AccessControl

        return AccessControl.objects.create(team=self.team, **kwargs)

    def _compile(self, query: str) -> tuple[str, HogQLContext]:
        from posthog.hogql.parser import parse_select

        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True)
        prepared = prepare_ast_for_printing(parse_select(query), context=context, dialect="clickhouse")
        assert prepared is not None
        return print_prepared_ast(prepared, context=context, dialect="clickhouse"), context

    def _id_list_placeholders(self, context: HogQLContext) -> dict[str, list]:
        return {k: v for k, v in context.values.items() if k.endswith("_sensitive") and isinstance(v, list)}

    def test_resource_denial_with_an_object_grant_narrows_instead_of_denying(self):
        # REST serves the dashboards route on an object grant alone and returns just the granted
        # dashboard. Removing system.dashboards outright made the granted dashboard unreachable.
        self._ac(resource="dashboard", access_level="none")
        self._ac(
            resource="dashboard",
            resource_id="dash-granted",
            access_level="viewer",
            organization_member=self.membership,
        )

        database = Database.create_for(team=self.team, user=self.user)
        assert "system.dashboards" not in database._denied_tables

        sql, context = self._compile("SELECT id FROM system.dashboards")
        placeholders = self._id_list_placeholders(context)
        assert list(placeholders.values()) == [["dash-granted"]]
        allow_key = next(iter(placeholders))
        assert f"in(toString(system__dashboards.id), %({allow_key})s)" in sql

    def test_object_grant_reaches_child_rows_of_the_granted_object(self):
        # The narrowing keys off the parent id on child tables, so a grant on one dashboard exposes
        # that dashboard's tiles and nothing else.
        self._ac(resource="dashboard", access_level="none")
        self._ac(
            resource="dashboard",
            resource_id="dash-granted",
            access_level="viewer",
            organization_member=self.membership,
        )

        sql, context = self._compile("SELECT id FROM system.dashboard_tiles")
        allow_key = next(iter(self._id_list_placeholders(context)))
        assert f"in(toString(system__dashboard_tiles.dashboard_id), %({allow_key})s)" in sql

    def test_resource_denial_still_denies_a_table_the_grant_cannot_narrow(self):
        # message_categories is team-level data under the "hog_flow" scope, so a per-flow grant says
        # nothing about which rows are readable. It has to keep failing closed.
        self._ac(resource="hog_flow", access_level="none")
        self._ac(
            resource="hog_flow",
            resource_id="flow-granted",
            access_level="viewer",
            organization_member=self.membership,
        )

        database = Database.create_for(team=self.team, user=self.user)
        assert "system.message_categories" in database._denied_tables

    @parameterized.expand([("data_modeling_views", "id"), ("data_modeling_jobs", "saved_query_id")])
    def test_denied_view_is_filtered_from_its_metadata_tables(self, table: str, column: str) -> None:
        view_id = "018f0000-0000-0000-0000-000000000002"
        self._ac(
            resource="warehouse_view", resource_id=view_id, access_level="none", organization_member=self.membership
        )

        sql, context = self._compile(f"SELECT status FROM system.{table}")

        placeholders = self._id_list_placeholders(context)
        assert list(placeholders.values()) == [[view_id]]
        deny_key = next(iter(placeholders))
        assert f"notIn(toString(system__{table}.{column}), %({deny_key})s)" in sql

    def _own_views(self, *names: str) -> list:
        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

        return [
            DataWarehouseSavedQuery.objects.create(
                team=self.team, name=name, query={"kind": "HogQLQuery", "query": "SELECT 1"}, created_by=self.user
            )
            for name in names
        ]

    def _view_rules(self, access_level: str, view_ids: list[str]) -> None:
        for view_id in view_ids:
            self._ac(
                resource="warehouse_view",
                resource_id=view_id,
                access_level=access_level,
                organization_member=self.membership,
            )

    def test_view_creator_drops_out_of_the_jobs_deny_list(self) -> None:
        own_view, _own_unruled_view = self._own_views("own_view", "own_unruled_view")
        other_view_id = "018f0000-0000-0000-0000-000000000003"
        self._view_rules("none", [str(own_view.id), other_view_id])

        sql, context = self._compile("SELECT status FROM system.data_modeling_jobs")

        assert list(self._id_list_placeholders(context).values()) == [[other_view_id]]
        assert "notIn(toString(system__data_modeling_jobs.saved_query_id)" in sql

    def test_view_creator_denied_only_their_own_view_gets_no_jobs_guard(self) -> None:
        (own_view,) = self._own_views("own_view")
        self._view_rules("none", [str(own_view.id)])

        sql, context = self._compile("SELECT status FROM system.data_modeling_jobs")

        assert self._id_list_placeholders(context) == {}
        assert "warehouse_view" not in context.access_control_restricted_resources

    def test_view_creator_without_resource_access_keeps_the_jobs_of_their_views(self) -> None:
        own_view, own_unruled_view = self._own_views("own_view", "own_unruled_view")
        other_view_id = "018f0000-0000-0000-0000-000000000003"
        self._ac(resource="warehouse_objects", access_level="none")
        self._view_rules("viewer", [str(own_view.id), other_view_id])

        sql, context = self._compile("SELECT status FROM system.data_modeling_jobs")

        keys = {tuple(v): k for k, v in self._id_list_placeholders(context).items()}
        grant_key = keys[tuple(sorted([str(own_view.id), other_view_id]))]
        owned_key = keys[(str(own_unruled_view.id),)]
        column = "toString(system__data_modeling_jobs.saved_query_id)"
        assert f"or(in({column}, %({grant_key})s), in({column}, %({owned_key})s))" in sql

    @parameterized.expand(
        [
            (f"{name}_{table}", resource_level, scope, parent, table, operator)
            for name, resource_level, operator in (
                ("resource_denied", "none", "in"),
                ("resource_granted", "editor", "notIn"),
            )
            for scope, parent, table in (
                ("dashboard", "dashboards", "dashboards"),
                ("account", "accounts", "_account_tagged_items"),
                ("account", "accounts", "_account_resource_notebooks"),
            )
        ]
    )
    def test_creator_keeps_their_own_denied_object(
        self, _name: str, resource_level: str, scope: str, parent: str, table: str, operator: str
    ) -> None:
        self._ac(resource="customer_analytics" if scope == "account" else scope, access_level=resource_level)
        self._ac(
            resource=scope,
            resource_id="018f0000-0000-0000-0000-000000000001",
            access_level="none" if resource_level == "editor" else "viewer",
            organization_member=self.membership,
        )

        sql, context = self._compile(f"SELECT id FROM system.{table}")
        assert f"{operator}(toString(system__{parent}.id)" in sql
        assert f"ifNull(equals(system__{parent}.created_by_id, {self.user.pk}), 0)" in sql
        assert sql.count("or(") == 1
        assert len(self._id_list_placeholders(context)) == 1


class TestDeniedTableError(BaseTest):
    """Test that denied tables show a helpful error message."""

    def test_denied_table_shows_access_error(self):
        """When a table is denied, error should say 'no access' not 'unknown'."""
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        # Enable access control feature
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        # Explicitly deny dashboard access
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            access_level="none",
        )

        database = Database.create_for(team=self.team, user=self.user)

        # Verify the table is in denied list
        assert "system.dashboards" in database._denied_tables

        # The other denial sites assert the type; this one pins what it reports to callers. The code
        # is what API clients should match on; the message is still a de-facto contract while
        # accountOpportunitiesLogic.ts matches on it.
        with self.assertRaises(TableAccessDeniedError) as cm:
            database.get_table("system.dashboards")

        assert cm.exception.table_name == "system.dashboards"
        assert cm.exception.code_name == "table_access_denied"
        assert str(cm.exception) == "You don't have access to table `system.dashboards`."

    @parameterized.expand(
        [
            ("member_with_none", "none", OrganizationMembership.Level.MEMBER, True),
            ("member_with_viewer", "viewer", OrganizationMembership.Level.MEMBER, False),
            ("admin_with_none", "none", OrganizationMembership.Level.ADMIN, False),
            ("no_user", None, OrganizationMembership.Level.MEMBER, False),
        ]
    )
    def test_trace_tables_follow_tracing_access(
        self, _name: str, access_level: str | None, level: OrganizationMembership.Level, denied: bool
    ) -> None:
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = level
        membership.save()
        if access_level is not None:
            AccessControl.objects.create(team=self.team, resource="tracing", access_level=access_level)

        database = Database.create_for(team=self.team, user=self.user if access_level is not None else None)

        if access_level is not None:
            denials = system_table_denials(self.team, self.user)
            assert ("posthog.trace_spans" in denials) is denied

        for table_name in ("posthog.trace_spans", "posthog.trace_attributes"):
            if denied:
                with self.assertRaises(TableAccessDeniedError):
                    database.get_table(table_name)
                assert table_name.split(".")[1] not in database.tables.children["posthog"].children
            else:
                database.get_table(table_name)

    @parameterized.expand(
        [
            ("key_with_tracing_scope", ["tracing:read"], False),
            ("key_without_tracing_scope", ["insight:read"], True),
            ("shared_link", None, True),
        ]
    )
    def test_trace_tables_follow_principal_scopes(self, _name: str, scopes: list[str] | None, denied: bool) -> None:
        from posthog.auth import ProjectSecretAPIKeyUser
        from posthog.models.project_secret_api_key import ProjectSecretAPIKey
        from posthog.models.sharing_configuration import SharingConfiguration
        from posthog.shared_link_user import SharedLinkUser

        principal: SharedLinkUser | ProjectSecretAPIKeyUser
        if scopes is None:
            principal = SharedLinkUser(SharingConfiguration(team=self.team, enabled=True))
        else:
            key = ProjectSecretAPIKey.objects.create(
                team=self.team, label="trace-tables", secure_value="sha256$" + "e" * 64, scopes=scopes
            )
            principal = ProjectSecretAPIKeyUser(key)

        database = Database.create_for(team=self.team, user=principal)

        assert ("trace_spans" not in database.tables.children["posthog"].children) is denied

    @parameterized.expand([(case.name, case) for case in _GATE_CASES])
    def test_materialized_view_over_trace_tables_follows_tracing_access(self, _name: str, case: "_GateCase") -> None:
        from posthog.hogql.database.database import read_posthog_table_scopes
        from posthog.hogql.parser import parse_select
        from posthog.hogql.resolver import resolve_types

        from posthog.models.scoping import team_scope

        from products.data_modeling.backend.facade.models import (
            DataModelingJob,
            DataModelingJobEngine,
            DataModelingJobRunMode,
            DataModelingJobStatus,
            DataWarehouseSavedQuery,
        )
        from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource
        from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

        self._restrict_resource(case.resource, case.access_level)
        backing_table = DataWarehouseTable.objects.create(
            team=self.team,
            name="slow_spans_backing",
            format="Parquet",
            url_pattern="https://bucket.example.com/slow_spans/*",
            columns={"name": "String"},
        )
        created_joins = [
            DataWarehouseJoin.objects.create(
                team=self.team,
                source_table_name=source,
                source_table_key=(
                    "if((SELECT count() FROM posthog.trace_spans) > 0, person_id, NULL)"
                    if target == "persons"
                    else "event"
                ),
                joining_table_name=target,
                joining_table_key="name",
                field_name=f"{target.rsplit('.', 1)[-1]}_join",
            )
            for source, target in case.joins
        ]
        if any(source.startswith("postgres.") for source, _target in case.joins):
            # Two sources sharing the `postgres.shop` namespace, so foreign keys link their tables.
            for source_id, tables in (
                ("shop", [("shop_postgres_orders", False)]),
                ("shop_archive", [("shop_postgres_customers", False), ("shop_postgres_archived_customers", True)]),
            ):
                shop = ExternalDataSource.objects.create(
                    team=self.team,
                    source_id=source_id,
                    connection_id=source_id,
                    status=ExternalDataSource.Status.COMPLETED,
                    source_type=ExternalDataSourceType.POSTGRES,
                    prefix="shop",
                )
                for table_name, deleted in tables:
                    DataWarehouseTable.objects.create(
                        team=self.team,
                        name=table_name,
                        format="Parquet",
                        url_pattern=f"https://bucket.example.com/{table_name}/*",
                        columns={"id": "String", "customer_id": "String"},
                        external_data_source=shop,
                        deleted=deleted,
                    )
        for _source, target in case.joins:
            if target.startswith("models."):
                DataWarehouseSavedQuery.objects.create(
                    team=self.team,
                    name=target.removeprefix("models."),
                    query={"query": "SELECT name FROM posthog.trace_spans"},
                    columns={"name": "String"},
                )
        expression = None
        if case.events_expression is not None:
            with team_scope(self.team.id, canonical=True):
                expression = DataWarehouseExpression.objects.create(
                    team=self.team, table_name="events", field_name="span_name", expression=case.events_expression
                )
        built_at = datetime.now(UTC) - timedelta(minutes=5)
        if case.upstream != "none":
            upstream = DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name="spans_src",
                query={"query": "SELECT name FROM posthog.trace_spans"},
                columns={"name": "String"},
            )
            DataWarehouseSavedQuery.objects.filter(id=upstream.id).update(created_at=built_at - timedelta(minutes=5))
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="slow_spans",
            query={"query": case.view_sql},
            columns={"name": "String"},
            table=backing_table,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=built_at,
            query_updated_at=built_at + timedelta(minutes=1) if case.edited_after_build else None,
        )
        if case.changed_after_build:
            for join in created_joins:
                join.delete()
            if expression is not None:
                with team_scope(self.team.id, canonical=True):
                    expression.expression = "''"
                    expression.save()
        if case.rebuilt_on_managed_warehouse:
            for engine, run_at in [
                (DataModelingJobEngine.CLICKHOUSE, built_at),
                (DataModelingJobEngine.MANAGED_WAREHOUSE, built_at + timedelta(minutes=2)),
            ]:
                job = DataModelingJob.objects.create(
                    team=self.team,
                    saved_query=saved_query,
                    status=DataModelingJobStatus.COMPLETED,
                    engine=engine,
                    last_run_at=run_at,
                )
                DataModelingJob.objects.filter(id=job.id).update(created_at=run_at)
        if case.upstream == "soft_deleted":
            upstream.soft_delete()
        if case.refreshed_incrementally_after_change:
            now = datetime.now(UTC)
            for run_mode, run_at in [
                (DataModelingJobRunMode.FULL_REFRESH, built_at),
                (DataModelingJobRunMode.INCREMENTAL, now + timedelta(minutes=1)),
            ]:
                job = DataModelingJob.objects.create(
                    team=self.team,
                    saved_query=saved_query,
                    status=DataModelingJobStatus.COMPLETED,
                    engine=DataModelingJobEngine.CLICKHOUSE,
                    run_mode=run_mode,
                    last_run_at=run_at,
                )
                DataModelingJob.objects.filter(id=job.id).update(created_at=run_at)
        context = self._materialized_views_context()

        with read_posthog_table_scopes() as read_scopes:
            if case.denied:
                with self.assertRaises(TableAccessDeniedError):
                    resolve_types(parse_select(f"SELECT name FROM {case.read_name}"), context, dialect="clickhouse")
            else:
                resolve_types(parse_select(f"SELECT name FROM {case.read_name}"), context, dialect="clickhouse")
                # Caches and async statuses check later readers against this.
                expected = (
                    case.recorded
                    if case.recorded is not None
                    else {"tracing"}
                    if "trace_spans" in case.view_sql
                    else set()
                )
                if case.recorded_includes is not None:
                    assert case.recorded_includes in read_scopes
                else:
                    assert read_scopes == expected

    @parameterized.expand([(case.name, case) for case in _UPSTREAM_CASES])
    def test_materialized_view_built_from_an_upstream_copy(self, _name: str, case: "_UpstreamCase") -> None:
        from posthog.hogql.parser import parse_select
        from posthog.hogql.resolver import resolve_types

        from posthog.models.activity_logging.activity_log import ActivityLog

        from products.data_modeling.backend.facade.models import (
            DataModelingJob,
            DataModelingJobEngine,
            DataModelingJobRunMode,
            DataModelingJobStatus,
            DataWarehouseSavedQuery,
        )
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable

        self._restrict_resource("tracing", "none")
        built_at = datetime.now(UTC) - timedelta(minutes=5)

        def backing(name: str) -> DataWarehouseTable:
            return DataWarehouseTable.objects.create(
                team=self.team,
                name=name,
                format="Parquet",
                url_pattern=f"https://bucket.example.com/{name}/*",
                columns={"name": "String"},
            )

        # Its copy was built 20 minutes before this one, from a definition that read spans. It now reads nothing.
        upstream = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="spans_src",
            query={
                "query": "SELECT name FROM inner_src"
                if case.scenario is _Upstream.READS_AN_EDITED_VIEW
                else "SELECT '' AS name"
            },
            columns={"name": "String"},
            table=backing("spans_src_backing"),
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=built_at - timedelta(minutes=20),
            query_updated_at=built_at + timedelta(minutes=case.upstream_edited_minutes),
        )
        # Created well before both builds, so only the upstream copy's own age can mark this one stale.
        DataWarehouseSavedQuery.objects.filter(id=upstream.id).update(created_at=built_at - timedelta(minutes=40))
        DataWarehouseTable.objects.filter(team=self.team, name="spans_src_backing").update(
            created_at=built_at - timedelta(minutes=40)
        )
        # (started, finished) minutes from this copy's build.
        jobs = {
            _Upstream.REBUILT_AFTER: [(-20, -20), (2, 2)],
            _Upstream.REBUILD_IN_FLIGHT: [(-20, -20), (-8, 1)],
            _Upstream.DEMATERIALIZED: [(-20, -20)],
        }.get(case.scenario, [])
        for started, finished in jobs:
            job = DataModelingJob.objects.create(
                team=self.team,
                saved_query=upstream,
                status=DataModelingJobStatus.COMPLETED,
                engine=DataModelingJobEngine.CLICKHOUSE,
                run_mode=DataModelingJobRunMode.FULL_REFRESH,
                last_run_at=built_at + timedelta(minutes=finished),
            )
            DataModelingJob.objects.filter(id=job.id).update(created_at=built_at + timedelta(minutes=started))
        if case.scenario is _Upstream.DEMATERIALIZED:
            DataWarehouseSavedQuery.objects.filter(id=upstream.id).update(is_materialized=False, last_run_at=None)
        if case.scenario is _Upstream.RENAMED_ONTO_READ_NAME:
            ActivityLog.objects.create(
                team_id=self.team.pk,
                scope="DataWarehouseSavedQuery",
                activity="updated",
                item_id=str(upstream.id),
                detail={
                    "changes": [
                        {
                            "type": "DataWarehouseSavedQuery",
                            "action": "changed",
                            "field": "name",
                            "before": "clean_src",
                            "after": "spans_src",
                        }
                    ]
                },
            )
        if case.scenario is _Upstream.READS_AN_EDITED_VIEW:
            inner = DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name="inner_src",
                query={"query": "SELECT '' AS name"},
                columns={"name": "String"},
                query_updated_at=built_at - timedelta(minutes=10),
            )
            DataWarehouseSavedQuery.objects.filter(id=inner.id).update(created_at=built_at - timedelta(minutes=40))
        if case.scenario is _Upstream.REPLACED_BY_A_TABLE:
            backing("old_spans_src")
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="slow_spans",
            query={"query": case.view_sql},
            columns={"name": "String"},
            table=backing("slow_spans_backing"),
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=built_at,
        )
        context = self._materialized_views_context()

        if case.denied:
            with self.assertRaises(TableAccessDeniedError):
                resolve_types(parse_select("SELECT name FROM slow_spans"), context, dialect="clickhouse")
        else:
            resolve_types(parse_select("SELECT name FROM slow_spans"), context, dialect="clickhouse")

    @parameterized.expand(
        [
            ("logs_none", "logs", "none", True),
            ("logs_viewer", "logs", "viewer", False),
            # Shares the `logs` resource, but a key's scopes gate only the product tables.
            ("system_logs_views_viewer", "logs", "viewer", False, "system.logs_views"),
            ("system_notebooks_none", "notebook", "none", True, "system.notebooks"),
            ("system_notebooks_viewer", "notebook", "viewer", False, "system.notebooks"),
            # A live read is narrowed to the grant, but the stored rows were narrowed to whoever submitted them.
            ("system_dashboards_object_grant_only", "dashboard", "none", True, "system.dashboards", "dash-granted"),
            # A live read drops the blocked dashboard's rows; the stored rows may still hold them.
            (
                "system_dashboards_object_blocked",
                "dashboard",
                "viewer",
                True,
                "system.dashboards",
                "dash-blocked",
                "none",
            ),
        ]
    )
    def test_stored_result_follows_access_to_what_it_read(
        self,
        _name: str,
        resource: str,
        access_level: str,
        denied: bool,
        read: str | None = None,
        granted_object_id: str | None = None,
        object_access_level: str = "viewer",
    ) -> None:
        from rest_framework.exceptions import PermissionDenied

        from posthog.query_status_access import assert_read_scopes_readable

        from products.access_control.backend.models.access_control import AccessControl

        self._restrict_resource(resource, access_level)
        if granted_object_id is not None:
            AccessControl.objects.create(
                team=self.team,
                resource=resource,
                resource_id=granted_object_id,
                access_level=object_access_level,
                organization_member=OrganizationMembership.objects.get(user=self.user, organization=self.organization),
            )
        read_scopes = {read or resource}

        if denied:
            with self.assertRaises(PermissionDenied):
                assert_read_scopes_readable(read_scopes, self.team, self.user)
        else:
            assert_read_scopes_readable(read_scopes, self.team, self.user)

    def test_key_scopes_do_not_gate_a_stored_system_table_read(self) -> None:
        from types import SimpleNamespace

        from rest_framework.request import Request

        from posthog.auth import PersonalAPIKeyAuthentication
        from posthog.models.personal_api_key import PersonalAPIKey
        from posthog.query_status_access import assert_read_scopes_readable

        # A key needs no `logs:read` to query system.logs_views live, so its stored rows need none either.
        authenticator = PersonalAPIKeyAuthentication()
        authenticator.personal_api_key = PersonalAPIKey(user=self.user, scopes=["query:read"])
        request = cast(Request, SimpleNamespace(successful_authenticator=authenticator))

        assert_read_scopes_readable({"system.logs_views"}, self.team, self.user, request)

    def test_a_system_table_read_records_its_resource(self) -> None:
        from posthog.hogql.database.database import read_posthog_table_scopes
        from posthog.hogql.parser import parse_select
        from posthog.hogql.resolver import resolve_types

        database = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(team_id=self.team.pk, database=database, enable_select_queries=True)
        with read_posthog_table_scopes() as read_scopes:
            resolve_types(parse_select("SELECT short_id FROM system.notebooks"), context, dialect="clickhouse")

        assert read_scopes == {"system.notebooks"}

    @parameterized.expand(
        [
            (f"{namespace}_{name}", resource, target, target_key, prefix, table_name, join_source, read_name)
            for namespace, resource, target, target_key in [
                ("posthog", "tracing", "posthog.trace_spans", "name"),
                ("system", "ticket", "system.support_tickets", "id"),
            ]
            for name, prefix, table_name, join_source, read_name in [
                ("join_on_dotted_name_read_by_stored_name", None, "stripe_charge", "stripe.charge", "stripe_charge"),
                ("join_on_stored_name_read_by_dotted_name", None, "stripe_charge", "stripe_charge", "stripe.charge"),
                (
                    "prefixed_source_join_on_dotted_name_read_by_stored_name",
                    "acme",
                    "acme_stripe_charge",
                    "stripe.acme.charge",
                    "acme_stripe_charge",
                ),
                (
                    "prefixed_source_join_on_stored_name_read_by_dotted_name",
                    "acme",
                    "acme_stripe_charge",
                    "acme_stripe_charge",
                    "stripe.acme.charge",
                ),
            ]
        ]
    )
    def test_join_on_either_name_of_a_synced_table_gates_the_copy(
        self,
        _name: str,
        resource: str,
        target: str,
        target_key: str,
        prefix: str | None,
        table_name: str,
        join_source: str,
        read_name: str,
    ) -> None:
        from posthog.hogql.parser import parse_select
        from posthog.hogql.resolver import resolve_types

        from products.data_tools.backend.facade.models import DataWarehouseJoin
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

        self._restrict_resource(resource, "none")
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="src",
            connection_id="conn",
            destination_id="dest",
            source_type="Stripe",
            prefix=prefix,
        )
        DataWarehouseTable.objects.create(
            team=self.team,
            name=table_name,
            format=DataWarehouseTable.TableFormat.Parquet,
            external_data_source=source,
            url_pattern="https://bucket.example.com/stripe_charge/*",
            columns={"id": "String"},
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name=join_source,
            source_table_key="id",
            joining_table_name=target,
            joining_table_key=target_key,
            field_name="spans",
        )
        self._materialized_view("charge_spans", f"SELECT id AS name FROM {read_name}", built_at=datetime.now(UTC))
        context = self._materialized_views_context()

        with self.assertRaises(TableAccessDeniedError):
            resolve_types(parse_select("SELECT name FROM charge_spans"), context, dialect="clickhouse")

    def test_one_materialized_views_upstream_edit_does_not_gate_another_view(self) -> None:
        from posthog.hogql.database.database import read_posthog_table_scopes
        from posthog.hogql.parser import parse_select
        from posthog.hogql.resolver import resolve_types

        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

        self._restrict_resource("tracing", "viewer")
        built_at = datetime.now(UTC)
        upstream_view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="edited_src", query={"query": "SELECT '' AS name"}, columns={"name": "String"}
        )
        DataWarehouseSavedQuery.objects.filter(id=upstream_view.id).update(
            created_at=built_at - timedelta(minutes=5), query_updated_at=built_at + timedelta(minutes=1)
        )
        self._materialized_view("stale_copy", "SELECT name FROM edited_src", built_at=built_at)
        self._materialized_view("fresh_copy", "SELECT '' AS name", built_at=built_at)
        context = self._materialized_views_context()

        with read_posthog_table_scopes():
            resolve_types(parse_select("SELECT name FROM stale_copy"), context, dialect="clickhouse")
        with read_posthog_table_scopes() as read_scopes:
            resolve_types(parse_select("SELECT name FROM fresh_copy"), context, dialect="clickhouse")

        assert read_scopes == set()

    def _restrict_resource(self, resource: str, access_level: str) -> None:
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.MEMBER
        )
        AccessControl.objects.create(team=self.team, resource=resource, access_level=access_level)

    def _materialized_view(
        self, name: str, sql: str, *, built_at: datetime, query_updated_at: datetime | None = None
    ) -> "DataWarehouseSavedQuery":
        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable

        backing_table = DataWarehouseTable.objects.create(
            team=self.team,
            name=f"{name}_backing",
            format="Parquet",
            url_pattern=f"https://bucket.example.com/{name}/*",
            columns={"name": "String"},
        )
        return DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=name,
            query={"query": sql},
            columns={"name": "String"},
            table=backing_table,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=built_at,
            query_updated_at=query_updated_at,
        )

    def _materialized_views_context(self) -> HogQLContext:
        from posthog.hogql.query import create_default_modifiers_for_team

        modifiers = create_default_modifiers_for_team(self.team, HogQLQueryModifiers(useMaterializedViews=True))
        database = Database.create_for(team=self.team, user=self.user, modifiers=modifiers)
        return HogQLContext(team_id=self.team.pk, database=database, modifiers=modifiers, enable_select_queries=True)

    def test_gate_query_count_does_not_grow_with_upstream_views(self) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from posthog.hogql_queries.access_controlled_resources import materialized_view_read_scopes

        from products.data_modeling.backend.facade.models import (
            DataModelingJob,
            DataModelingJobEngine,
            DataModelingJobRunMode,
            DataModelingJobStatus,
            DataWarehouseSavedQuery,
        )
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable

        built_at = datetime.now(UTC) - timedelta(minutes=5)

        def materialized(name: str, sql: str, minutes_before: int) -> DataWarehouseSavedQuery:
            view = DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=name,
                query={"query": sql},
                columns={"name": "String"},
                table=DataWarehouseTable.objects.create(
                    team=self.team,
                    name=f"{name}_backing",
                    format="Parquet",
                    url_pattern=f"https://bucket.example.com/{name}/*",
                    columns={"name": "String"},
                ),
                is_materialized=True,
                status=DataWarehouseSavedQuery.Status.COMPLETED,
            )
            run_at = built_at - timedelta(minutes=minutes_before)
            job = DataModelingJob.objects.create(
                team=self.team,
                saved_query=view,
                status=DataModelingJobStatus.COMPLETED,
                engine=DataModelingJobEngine.CLICKHOUSE,
                run_mode=DataModelingJobRunMode.FULL_REFRESH,
                last_run_at=run_at,
            )
            DataModelingJob.objects.filter(id=job.id).update(created_at=run_at)
            DataWarehouseSavedQuery.objects.filter(id=view.id).update(created_at=run_at - timedelta(minutes=1))
            return view

        for index in range(3):
            materialized(f"upstream_{index}", "SELECT '' AS name", 20)

        def queries_to_gate(upstream_count: int) -> int:
            sql = " UNION ALL ".join(f"SELECT name FROM upstream_{index}" for index in range(upstream_count))
            materialized(f"over_{upstream_count}", sql, 0)
            database = Database.create_for(team=self.team)
            table = database.get_table(f"over_{upstream_count}")
            assert isinstance(table, S3Table)
            with CaptureQueriesContext(connection) as captured:
                assert materialized_view_read_scopes(table, self.team) == frozenset()
            return len(captured.captured_queries)

        assert queries_to_gate(3) == queries_to_gate(1)

    @parameterized.expand(
        [
            (f"{namespace}_{name}", resource, scope, name, upstream_materialized, jobs, denied)
            for namespace, resource, scope in [
                ("posthog", "tracing", "tracing"),
                ("system", "ticket", "system.support_tickets"),
            ]
            for name, upstream_materialized, jobs, denied in [
                ("upstream_copy_built_before_its_edit", True, [("full_refresh", 10, ["tracing"], "upstream")], True),
                (
                    "incremental_run_after_upstream_edit",
                    False,
                    [("full_refresh", 10, ["tracing"]), ("incremental", 4, [])],
                    True,
                ),
                (
                    "full_refresh_after_upstream_edit",
                    False,
                    [("full_refresh", 10, ["tracing"]), ("full_refresh", 4, [])],
                    False,
                ),
                (
                    "failed_incremental_retains_rows",
                    False,
                    [("full_refresh", 10, []), ("incremental", 4, ["tracing"], "failed")],
                    True,
                ),
                (
                    "cancelled_incremental_retains_rows",
                    False,
                    [("full_refresh", 10, []), ("incremental", 4, ["tracing"], "cancelled")],
                    True,
                ),
                (
                    "running_incremental_retains_rows",
                    False,
                    [("full_refresh", 10, []), ("incremental", 4, ["tracing"], "running")],
                    True,
                ),
                (
                    "failed_full_refresh_retains_partial_rows",
                    False,
                    [("full_refresh", 10, []), ("full_refresh", 4, ["tracing"], "failed")],
                    True,
                ),
                (
                    "incremental_retry_keeps_failed_attempts_rows",
                    False,
                    [("full_refresh", 12, []), ("incremental", 10, ["tracing"], "failed"), ("incremental", 4, [])],
                    True,
                ),
                (
                    "failed_full_refresh_is_not_a_reset",
                    False,
                    [("full_refresh", 10, ["tracing"]), ("full_refresh", 4, [], "failed")],
                    True,
                ),
                (
                    "completed_full_refresh_replaces_failed_rows",
                    False,
                    [("full_refresh", 12, []), ("incremental", 10, ["tracing"], "failed"), ("full_refresh", 4, [])],
                    False,
                ),
                ("upstream_unmaterialized_after_build", True, [("full_refresh", 10, ["tracing"], "upstream")], True),
                ("upstream_renamed_after_build", False, [("full_refresh", 4, ["tracing"])], True),
                ("upstream_removed_after_build", False, [("full_refresh", 4, ["tracing"])], True),
                ("build_before_scopes_were_recorded", False, [("full_refresh", 4, None)], False),
            ]
        ]
    )
    def test_materialized_view_is_gated_on_what_its_builds_read(
        self,
        _case_name: str,
        resource: str,
        scope: str,
        name: str,
        upstream_materialized: bool,
        jobs: list[tuple],
        denied: bool,
    ) -> None:
        from posthog.hogql.database.database import read_posthog_table_scopes
        from posthog.hogql.parser import parse_select
        from posthog.hogql.query import create_default_modifiers_for_team
        from posthog.hogql.resolver import resolve_types

        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl
        from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.MEMBER
        )
        AccessControl.objects.create(team=self.team, resource=resource, access_level="none")
        now = datetime.now(UTC)

        def materialized(view_name: str, sql: str, edited_at: datetime | None = None) -> DataWarehouseSavedQuery:
            return DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=view_name,
                query={"query": sql},
                columns={"name": "String"},
                table=DataWarehouseTable.objects.create(
                    team=self.team,
                    name=f"{view_name}_backing",
                    format="Parquet",
                    url_pattern=f"https://bucket.example.com/{view_name}/*",
                    columns={"name": "String"},
                ),
                is_materialized=True,
                status=DataWarehouseSavedQuery.Status.COMPLETED,
                last_run_at=now - timedelta(minutes=1),
                query_updated_at=edited_at,
            )

        # The current definitions reveal no restricted tables and predate the downstream build.
        upstream_sql = "SELECT 'GET /' AS name"
        upstream = None
        if upstream_materialized:
            upstream = materialized("upstream", upstream_sql, edited_at=now - timedelta(minutes=30))
        elif name == "upstream_renamed_after_build":
            DataWarehouseSavedQuery.objects.create(
                team=self.team, name="renamed_upstream", query={"query": upstream_sql}, columns={"name": "String"}
            )
        elif name != "upstream_removed_after_build":
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name="upstream",
                query={"query": upstream_sql},
                columns={"name": "String"},
                query_updated_at=now - timedelta(minutes=30),
            )
        downstream = materialized("slow_spans", "SELECT name FROM upstream")
        DataWarehouseSavedQuery.objects.filter(team=self.team).update(created_at=now - timedelta(minutes=40))
        for run_mode, minutes_ago, read_scopes, *kind in jobs:
            job_kind = kind[0] if kind else "completed"
            run_at = now - timedelta(minutes=minutes_ago)
            job = DataModelingJob.objects.create(
                team=self.team,
                saved_query=upstream if job_kind == "upstream" else downstream,
                status=DataModelingJob.Status.COMPLETED if job_kind == "upstream" else job_kind.title(),
                last_run_at=run_at,
                run_mode=run_mode,
                read_scopes=[scope if read == "tracing" else read for read in read_scopes]
                if read_scopes is not None
                else None,
            )
            DataModelingJob.objects.filter(id=job.id).update(created_at=run_at)
        if upstream_materialized:
            job = DataModelingJob.objects.create(
                team=self.team,
                saved_query=downstream,
                status=DataModelingJob.Status.COMPLETED,
                run_mode="full_refresh",
                last_run_at=now - timedelta(minutes=4),
                read_scopes=[scope],
            )
            DataModelingJob.objects.filter(id=job.id).update(created_at=now - timedelta(minutes=4))
        if name == "upstream_unmaterialized_after_build":
            assert upstream is not None
            DataWarehouseSavedQuery.objects.filter(pk=upstream.pk).update(is_materialized=False, last_run_at=None)
        modifiers = create_default_modifiers_for_team(self.team, HogQLQueryModifiers(useMaterializedViews=True))
        database = Database.create_for(team=self.team, user=self.user, modifiers=modifiers)
        context = HogQLContext(team_id=self.team.pk, database=database, modifiers=modifiers, enable_select_queries=True)

        with read_posthog_table_scopes() as read_scopes:
            if denied:
                with self.assertRaises(TableAccessDeniedError):
                    resolve_types(parse_select("SELECT name FROM slow_spans"), context, dialect="clickhouse")
            else:
                resolve_types(parse_select("SELECT name FROM slow_spans"), context, dialect="clickhouse")
                assert read_scopes == set()

    @parameterized.expand([("name", True), ("row_count", False)])
    def test_table_rename_after_build_marks_copies_stale(self, field: str, stale: bool) -> None:
        from posthog.hogql_queries.access_controlled_resources import _virtual_fields_changed_since
        from posthog.models.activity_logging.activity_log import ActivityLog

        built_at = datetime.now(UTC) - timedelta(minutes=5)
        ActivityLog.objects.create(
            team_id=self.team.pk,
            scope="DataWarehouseTable",
            activity="updated",
            item_id="1",
            detail={"changes": [{"type": "DataWarehouseTable", "action": "changed", "field": field}]},
        )

        assert _virtual_fields_changed_since(built_at, self.team) is stale

    def test_unknown_table_still_shows_unknown_error(self):
        """Tables that don't exist should still show 'unknown' error."""
        database = Database.create_for(team=self.team, user=self.user)

        with self.assertRaises(QueryError) as cm:
            database.get_table("system.nonexistent_table")

        assert "Unknown table" in str(cm.exception)


class TestBuildReadScopeContext(SimpleTestCase):
    @parameterized.expand(
        [
            ("posthog", "SELECT name FROM posthog.trace_spans", "tracing"),
            ("system", "SELECT id FROM system.support_tickets", "system.support_tickets"),
        ]
    )
    def test_compiler_reads_cross_the_materialization_thread_and_task_boundaries(
        self, _name: str, query: str, scope: str
    ) -> None:
        import asyncio

        from asgiref.sync import async_to_sync

        from posthog.hogql.database.database import read_posthog_table_scopes
        from posthog.hogql.parser import parse_select
        from posthog.hogql.resolver import resolve_types

        from posthog.sync import database_sync_to_async_pool

        async def compile_query() -> None:
            context = HogQLContext(team_id=1, database=Database(), enable_select_queries=True)
            await asyncio.wait_for(
                database_sync_to_async_pool(resolve_types)(parse_select(query), context, dialect="clickhouse"),
                timeout=30,
            )

        with read_posthog_table_scopes() as reads:
            async_to_sync(compile_query)()
        assert scope in reads


class TestDeniedTableName(SimpleTestCase):
    @parameterized.expand(
        [
            ("scoped_posthog_table", {"tracing"}, "posthog.trace_attributes"),
            ("root_product_table", {"logs"}, "logs"),
            ("product_without_a_root_table", {"metrics"}, "posthog.metrics"),
            ("system_table", {"system.notebooks"}, "system.notebooks"),
        ]
    )
    def test_names_a_table_for_every_gated_resource(self, _name: str, scopes: set[str], expected: str) -> None:
        from posthog.hogql.database.database import denied_table_name

        assert denied_table_name(scopes) == expected


class TestAccessControlIntegration(BaseTest):
    """Integration tests for access control in HogQL queries."""

    def _compile_select(self, query: str, context: HogQLContext) -> str:
        """Helper to compile a HogQL query to ClickHouse SQL."""
        from posthog.hogql.parser import parse_select

        node = parse_select(query)
        prepared = prepare_ast_for_printing(node, context=context, dialect="clickhouse")
        assert prepared is not None
        return print_prepared_ast(prepared, context=context, dialect="clickhouse")

    def test_admin_can_query_system_dashboards(self):
        """Admin users should be able to query system.dashboards without restrictions."""
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=self.user,
            enable_select_queries=True,
        )

        # Should compile without errors
        sql = self._compile_select("SELECT id, name FROM system.dashboards", context)
        # Should not have complex access control WHERE clauses
        assert "id" in sql
        assert "name" in sql

    @parameterized.expand(
        [
            ("dashboards",),
            ("_account_tagged_items",),
            ("_account_resource_notebooks",),
            ("_ticket_tagged_items",),
            ("_ticket_assignments",),
            ("_ticket_assignee_roles",),
            ("_replay_scanner_sweep_states",),
        ]
    )
    def test_query_without_user_fails_on_scoped_table(self, table: str) -> None:
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=None,
            enable_select_queries=True,
        )

        with self.assertRaises(TableAccessDeniedError):
            self._compile_select(f"SELECT id FROM system.{table}", context)

    def test_query_without_user_works_for_unscoped_tables(self):
        """Unscoped system tables should still be queryable without user context."""
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            user=None,
            enable_select_queries=True,
        )

        sql = self._compile_select("SELECT id, name FROM system.cohorts", context)
        assert "id" in sql
        assert "name" in sql


@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestWarehouseTableAccessControl(BaseTest):
    """
    Per-object access control for warehouse tables.
    Each DataWarehouseTable is an object of the "warehouse_table" resource (with "warehouse_objects"
    as the inheritance parent). Resource-level "none" should resolve identically to per-object "none".
    """

    def setUp(self):
        super().setUp()
        from posthog.constants import AvailableFeature

        from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        self.credential = DataWarehouseCredential.objects.create(
            access_key="blah", access_secret="blah", team=self.team
        )
        self.allowed_table = DataWarehouseTable.objects.create(
            name="allowed_table",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            credential=self.credential,
            url_pattern="s3://bucket/allowed/*",
            columns={"id": "String"},
        )
        self.denied_table = DataWarehouseTable.objects.create(
            name="denied_table",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            credential=self.credential,
            url_pattern="s3://bucket/denied/*",
            columns={"id": "String"},
        )

    def _create_ac(self, *, resource, access_level, resource_id=None, role=None, member=None):
        from products.access_control.backend.models.access_control import AccessControl

        return AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member=member,
            role=role,
        )

    def _membership(self):
        return OrganizationMembership.objects.get(user=self.user, organization=self.organization)

    @parameterized.expand([("full", None), ("filtered", {"allowed_table", "denied_table"})])
    def test_object_level_deny_filters_schema_and_cache_key(
        self, _label: str, schema_table_names: set[str] | None
    ) -> None:
        self._create_ac(
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user, schema_table_names=schema_table_names)

        # Schema filtering: the denied table is dropped from the schema, the allowed one stays.
        assert "denied_table" in database._denied_tables
        assert "allowed_table" not in database._denied_tables
        # Cache correctness: the same deny lands in blocked_resource_ids_by_scope, which feeds the
        # query cache key, so a denied user can't be served another user's cached rows.
        assert database.user_access_control is not None
        assert str(self.denied_table.id) in database.user_access_control.blocked_resource_ids_by_scope.get(
            "warehouse_table", set()
        )
        serialized = database.serialize(
            HogQLContext(team_id=self.team.pk, database=database), include_only=schema_table_names
        )
        assert "allowed_table" in serialized
        assert "denied_table" not in serialized

    def test_source_denial_reaches_its_tables_but_not_self_managed(self):
        # The gate resolves each table through RESOURCE_FALLBACK_MAP, so a rule about a source must
        # deny the tables it syncs while leaving tables no source owns untouched. Pins the gate's
        # resolution call: a per-table or umbrella test passes even if the gate stops consulting the
        # source, this one doesn't.
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="src",
            connection_id="conn",
            destination_id="dest",
            source_type="Stripe",
            prefix="stripe_",
        )
        sourced_table = DataWarehouseTable.objects.create(
            name="stripe_customers",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            credential=self.credential,
            external_data_source=source,
            url_pattern="s3://bucket/stripe/*",
            columns={"id": "String"},
        )
        self._create_ac(
            resource="external_data_source",
            resource_id=str(source.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user)

        assert sourced_table.name in database._denied_tables
        # allowed_table has no source, so no rule about sources may reach it.
        assert "allowed_table" not in database._denied_tables

    @parameterized.expand([("denied", True), ("no_rule", False)])
    def test_query_log_warehouse_table_ids_hides_denied_table_ids(self, _label: str, deny: bool):
        from posthog.hogql.parser import parse_select

        if deny:
            self._create_ac(
                resource="warehouse_table",
                resource_id=str(self.denied_table.id),
                access_level="none",
                member=self._membership(),
            )

        database = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(
            team_id=self.team.pk, team=self.team, user=self.user, database=database, enable_select_queries=True
        )
        prepared = prepare_ast_for_printing(
            parse_select("SELECT warehouse_table_ids FROM query_log"), context=context, dialect="clickhouse"
        )
        assert prepared is not None
        sql = print_prepared_ast(prepared, context=context, dialect="clickhouse")

        printed_values = list(context.values.values())
        assert (str(self.denied_table.id) in printed_values) is deny
        assert str(self.allowed_table.id) not in printed_values
        assert ("arrayFilter" in sql) is deny

    def test_system_tables_listing_hides_denied_tables_and_tables_of_a_denied_source(self):
        from posthog.hogql.parser import parse_select

        from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource

        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="src",
            connection_id="conn",
            destination_id="dest",
            source_type="Stripe",
            prefix="stripe_",
        )
        sourced_table = DataWarehouseTable.objects.create(
            name="stripe_customers",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            credential=self.credential,
            external_data_source=source,
            url_pattern="s3://bucket/stripe/*",
            columns={"id": "String"},
        )
        self._create_ac(
            resource="external_data_source",
            resource_id=str(source.id),
            access_level="none",
            member=self._membership(),
        )
        self._create_ac(
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            member=self._membership(),
        )

        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True)
        prepared = prepare_ast_for_printing(
            parse_select("SELECT name, columns FROM system.data_warehouse_tables"),
            context=context,
            dialect="clickhouse",
        )
        assert prepared is not None
        sql = print_prepared_ast(prepared, context=context, dialect="clickhouse")

        deny_lists = {k: v for k, v in context.values.items() if k.endswith("_sensitive") and isinstance(v, list)}
        assert list(deny_lists.values()) == [sorted([str(sourced_table.id), str(self.denied_table.id)])]
        deny_key = next(iter(deny_lists))
        assert f"notIn(toString(system__data_warehouse_tables.id), %({deny_key})s)" in sql

    def test_warehouse_objects_resource_none_denies_all_tables(self):
        self._create_ac(resource="warehouse_objects", access_level="none")

        database = Database.create_for(team=self.team, user=self.user)

        # Both tables become inaccessible because warehouse_table inherits warehouse_objects
        assert "denied_table" in database._denied_tables
        assert "allowed_table" in database._denied_tables
        assert "system.data_warehouse_tables" in database._denied_tables
        assert "system.data_modeling_views" in database._denied_tables
        assert "system.data_modeling_jobs" in database._denied_tables

    def test_warehouse_objects_resource_none_plus_specific_member_grant(self):
        # User has no warehouse_objects access, but has explicit viewer on allowed_table.
        self._create_ac(resource="warehouse_objects", access_level="none")
        self._create_ac(
            resource="warehouse_table",
            resource_id=str(self.allowed_table.id),
            access_level="viewer",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user)

        # Specific grant wins: allowed_table is reachable, denied_table is not.
        assert "allowed_table" not in database._denied_tables
        assert "denied_table" in database._denied_tables

    def test_org_admin_bypasses_warehouse_acl(self):
        membership = self._membership()
        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

        self._create_ac(
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            member=membership,
        )

        database = Database.create_for(team=self.team, user=self.user)

        assert "denied_table" not in database._denied_tables
        assert "allowed_table" not in database._denied_tables

    def test_no_user_fails_closed_for_warehouse_tables(self):
        database = Database.create_for(team=self.team, user=None)

        assert "denied_table" in database._denied_tables
        assert "allowed_table" in database._denied_tables

    def test_bypass_warehouse_access_control_skips_warehouse_acl(self):
        self._create_ac(
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user, bypass_warehouse_access_control=True)

        assert "denied_table" not in database._denied_tables
        assert "allowed_table" not in database._denied_tables

    def test_bypass_warehouse_access_control_skips_warehouse_acl_without_user(self):
        # The classic background-job case: no user, but the caller explicitly opts in.
        database = Database.create_for(team=self.team, user=None, bypass_warehouse_access_control=True)

        assert "denied_table" not in database._denied_tables
        assert "allowed_table" not in database._denied_tables

    def test_to_printed_hogql_bypass_prints_warehouse_table_userless(self):
        # Guards the fail-closed fix: query runners print the response HogQL userless right after the
        # user-scoped execute. Without the bypass, that print fails closed on a warehouse table; the param
        # must reach the database so warehouse-backed insights don't 500 on the print.
        from posthog.hogql.parser import parse_select
        from posthog.hogql.printer import to_printed_hogql

        query = parse_select("SELECT id FROM allowed_table")
        with self.assertRaises(QueryError):
            to_printed_hogql(query, self.team)
        printed = to_printed_hogql(query, self.team, bypass_warehouse_access_control=True)
        assert "allowed_table" in printed

    def test_denied_table_lookup_raises_access_error(self):
        self._create_ac(
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user)

        with self.assertRaises(TableAccessDeniedError):
            database.get_table("denied_table")

    @parameterized.expand(
        [
            ("no_rules", None, True),
            ("source_denied", "external_data_source", False),
            ("all_tables_denied", "warehouse_objects", False),
            # A row that kept its synced table answers to that table's rules, not its source's.
            ("kept_table_denied", "warehouse_table", False),
        ]
    )
    def test_dual_mode_live_only_table_follows_its_source(
        self, _label: str, denied_resource: str | None, expected_visible: bool
    ) -> None:
        from products.warehouse_sources.backend.facade.models import (
            DataWarehouseTable,
            ExternalDataSchema,
            ExternalDataSource,
        )

        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="src",
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=True,
            prefix="pg",
            job_inputs={"schema": "public"},
        )
        kept_table = (
            DataWarehouseTable.objects.create(
                name="pg_invoices",
                format=DataWarehouseTable.TableFormat.Parquet,
                team=self.team,
                credential=self.credential,
                external_data_source=source,
                url_pattern="s3://bucket/invoices/*",
                columns={"id": "String"},
            )
            if denied_resource == "warehouse_table"
            else None
        )
        ExternalDataSchema.objects.create(
            team=self.team,
            name="public.invoices",
            source=source,
            table=kept_table,
            should_sync=False,
            live_query_enabled=True,
            sync_type_config={
                "schema_metadata": {
                    "columns": [{"name": "id", "data_type": "integer", "is_nullable": False}],
                    "source_schema": "public",
                    "source_table_name": "invoices",
                }
            },
        )
        if denied_resource == "external_data_source":
            self._create_ac(
                resource=denied_resource, resource_id=str(source.id), access_level="none", member=self._membership()
            )
        elif kept_table is not None:
            self._create_ac(
                resource=denied_resource, resource_id=str(kept_table.id), access_level="none", member=self._membership()
            )
        elif denied_resource is not None:
            self._create_ac(resource=denied_resource, access_level="none")

        database = Database.create_for(team=self.team, user=self.user, connection_id=str(source.id))

        assert database.has_table("public.invoices") is expected_visible
        if not expected_visible:
            with self.assertRaises(TableAccessDeniedError):
                database.get_table("public.invoices")


class TestWarehouseTableAccessControlFlagOff(BaseTest):
    """Regression guard: with hogql-warehouse-access-control off, nothing is filtered."""

    def setUp(self):
        super().setUp()
        from posthog.constants import AvailableFeature

        from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        credential = DataWarehouseCredential.objects.create(access_key="blah", access_secret="blah", team=self.team)
        self.table = DataWarehouseTable.objects.create(
            name="some_table",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            credential=credential,
            url_pattern="s3://bucket/some_table/*",
            columns={"id": "String"},
        )

    @patch("posthoganalytics.feature_enabled", new=Mock(return_value=False))
    def test_warehouse_table_acl_off_keeps_all_tables(self):
        from products.access_control.backend.models.access_control import AccessControl

        # Even an explicit deny row should be ignored when the FF is off.
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(self.table.id),
            access_level="none",
            organization_member=membership,
        )

        database = Database.create_for(team=self.team, user=self.user)

        assert "some_table" not in database._denied_tables


@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestWarehouseAccessControlEndToEnd(BaseTest):
    """End-to-end: execute_hogql_query (the SQL editor path) raises QueryError
    on a denied warehouse table without ever reaching ClickHouse."""

    def setUp(self):
        super().setUp()
        from posthog.constants import AvailableFeature

        from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        self.membership = membership
        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        self.denied_table = DataWarehouseTable.objects.create(
            name="denied_warehouse_table",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            credential=credential,
            url_pattern="s3://bucket/denied/*",
            columns={"id": "String"},
        )

    def test_execute_hogql_query_raises_on_denied_warehouse_table(self):
        from posthog.hogql.query import execute_hogql_query

        from products.access_control.backend.models.access_control import AccessControl

        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            organization_member=self.membership,
        )

        # The other tests only assert the table lands in _denied_tables. This one verifies that
        # a table in _denied_tables actually makes the real query path error out.
        database = Database.create_for(team=self.team, user=self.user)
        assert "denied_warehouse_table" in database._denied_tables

        with self.assertRaises(TableAccessDeniedError) as cm:
            execute_hogql_query(
                query="SELECT id FROM denied_warehouse_table",
                team=self.team,
                user=self.user,
            )
        assert cm.exception.table_name == "denied_warehouse_table"

    def test_execute_hogql_query_raises_on_denied_warehouse_table_reached_through_a_join(self):
        """A denied table reached through a join must raise the access error too. It is absent from
        the schema exactly like a deleted one, so without special handling the join is dropped and
        the denial surfaces as "Field not found", indistinguishable from a typo."""
        from posthog.hogql.query import execute_hogql_query

        from products.access_control.backend.models.access_control import AccessControl
        from products.data_tools.backend.models.join import DataWarehouseJoin

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="denied_warehouse_table",
            joining_table_key="id",
            field_name="denied_join",
        )
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            organization_member=self.membership,
        )

        with self.assertRaises(TableAccessDeniedError) as cm:
            execute_hogql_query(
                query="SELECT person.denied_join.id FROM events",
                team=self.team,
                user=self.user,
            )
        assert cm.exception.table_name == "denied_warehouse_table"

    def test_schema_serialization_omits_a_join_to_a_denied_warehouse_table(self):
        from products.access_control.backend.models.access_control import AccessControl
        from products.data_tools.backend.models.join import DataWarehouseJoin

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="properties.email",
            joining_table_name="denied_warehouse_table",
            joining_table_key="id",
            field_name="denied_join",
        )

        # events.person is a lazy join only in this mode. Every other mode serializes it as a
        # field traverser, which has no nested field list.
        modifiers = HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED)

        def serialized_fields() -> tuple[set[str], set[str]]:
            database = Database.create_for(team=self.team, user=self.user, modifiers=modifiers)
            context = HogQLContext(
                team_id=self.team.pk, team=self.team, database=database, user=self.user, modifiers=modifiers
            )
            serialized = database.serialize(
                context, include_only={"persons", "events"}, include_hidden_posthog_tables=True
            )
            persons_fields = set(serialized["persons"].fields.keys())
            person_join_fields = set(serialized["events"].fields["person"].fields or [])
            return persons_fields, person_join_fields

        persons_fields, person_join_fields = serialized_fields()
        assert "denied_join" in persons_fields
        assert "denied_join" in person_join_fields

        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            organization_member=self.membership,
        )

        persons_fields, person_join_fields = serialized_fields()
        assert "denied_join" not in persons_fields
        assert "id" in persons_fields
        assert "denied_join" not in person_join_fields

    def test_execute_hogql_query_bypass_warehouse_access_control_skips_denial(self):
        """bypass_warehouse_access_control opt-in should let the query past the access control gate
        (downstream may still fail because there's no real S3 data, but the
        gate must not block it)."""
        from posthog.hogql.context import HogQLContext
        from posthog.hogql.query import execute_hogql_query

        from products.access_control.backend.models.access_control import AccessControl

        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(self.denied_table.id),
            access_level="none",
            organization_member=self.membership,
        )

        context = HogQLContext(
            team_id=self.team.pk, team=self.team, user=self.user, bypass_warehouse_access_control=True
        )
        try:
            execute_hogql_query(
                query="SELECT id FROM denied_warehouse_table",
                team=self.team,
                user=self.user,
                context=context,
            )
        except TableAccessDeniedError as e:
            raise AssertionError(f"bypass was not honored: {e}")
        except Exception:
            # Downstream errors (missing S3, etc.) are expected and irrelevant
            # to whether ACL was bypassed.
            pass


@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestWarehouseViewAccessControl(BaseTest):
    """Per-object access control warehouse views (DataWarehouseSavedQuery)."""

    def setUp(self):
        super().setUp()
        from posthog.constants import AvailableFeature

        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        self.allowed_view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="allowed_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )
        self.denied_view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="denied_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )

    def _create_ac(self, *, resource, access_level, resource_id=None, role=None, member=None):
        from products.access_control.backend.models.access_control import AccessControl

        return AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member=member,
            role=role,
        )

    def _membership(self):
        return OrganizationMembership.objects.get(user=self.user, organization=self.organization)

    def test_object_level_deny_filters_schema_and_cache_key(self):
        self._create_ac(
            resource="warehouse_view",
            resource_id=str(self.denied_view.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user)

        # Schema filtering: the denied view is dropped from the schema, the allowed one stays.
        assert "denied_view" in database._denied_tables
        assert "allowed_view" not in database._denied_tables
        # Cache correctness: the same deny lands in blocked_resource_ids_by_scope, which feeds the
        # query cache key, so a denied user can't be served another user's cached rows.
        assert database.user_access_control is not None
        assert str(self.denied_view.id) in database.user_access_control.blocked_resource_ids_by_scope.get(
            "warehouse_view", set()
        )

    def test_warehouse_objects_resource_none_denies_all_views(self):
        self._create_ac(resource="warehouse_objects", access_level="none")

        database = Database.create_for(team=self.team, user=self.user)

        assert "denied_view" in database._denied_tables
        assert "allowed_view" in database._denied_tables

    def test_no_user_fails_closed_for_warehouse_views(self):
        database = Database.create_for(team=self.team, user=None)

        assert "denied_view" in database._denied_tables
        assert "allowed_view" in database._denied_tables

    def test_bypass_warehouse_access_control_skips_warehouse_view_acl(self):
        self._create_ac(
            resource="warehouse_view",
            resource_id=str(self.denied_view.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user, bypass_warehouse_access_control=True)

        assert "denied_view" not in database._denied_tables
        assert "allowed_view" not in database._denied_tables

    def test_shared_link_user_skips_warehouse_view_acl_but_hides_system_tables(self):
        self._create_ac(
            resource="warehouse_view",
            resource_id=str(self.denied_view.id),
            access_level="none",
            member=self._membership(),
        )
        viewer = SharedLinkUser(SharingConfiguration(team=self.team, enabled=True))

        database = Database.create_for(team=self.team, user=viewer)

        # A shared-link viewer executes without warehouse access control - the deny is skipped.
        assert "denied_view" not in database._denied_tables
        assert "allowed_view" not in database._denied_tables
        # But scoped system tables stay hidden, exactly like a userless build.
        assert "system.dashboards" in database._denied_tables

    def test_shared_link_user_requires_enabled_configuration(self):
        with self.assertRaises(ValueError):
            SharedLinkUser(SharingConfiguration(team=self.team, enabled=False))

    def test_shared_link_cache_key_differs_from_denied_member(self):
        # Resource-level deny: no per-object IDs land in the cache payload, so the restriction
        # lists alone must keep the two principals' cache keys apart.
        self._create_ac(resource="warehouse_objects", access_level="none")
        query = HogQLQuery(query="SELECT id FROM denied_view")
        shared_user = cast(User, SharedLinkUser(SharingConfiguration(team=self.team, enabled=True)))

        shared_key = get_query_runner(query, self.team, user=shared_user).get_cache_key()
        denied_key = get_query_runner(query, self.team, user=self.user).get_cache_key()

        # A shared-link run executes with the warehouse bypass and writes its result to cache;
        # if the keys collided, the denied member would be served that result on a cache hit
        assert shared_key != denied_key

        # Queries touching no access-controlled tables keep sharing one cache entry across
        # principals - the partition must not cost public dashboards their warmed cache results
        events_query = HogQLQuery(query="SELECT count() FROM events")
        assert (
            get_query_runner(events_query, self.team, user=shared_user).get_cache_key()
            == get_query_runner(events_query, self.team, user=self.user).get_cache_key()
        )

    def test_synthetic_principal_skips_warehouse_view_acl(self):
        self._create_ac(
            resource="warehouse_view",
            resource_id=str(self.denied_view.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=SyntheticUser(self.team, "test-token"))

        # Service-token principals bypass warehouse access control by design (see Database.create_for).
        assert "denied_view" not in database._denied_tables
        assert "system.dashboards" in database._denied_tables

    @parameterized.expand([("denied", True), ("no_rule", False)])
    def test_query_log_saved_query_ids_hides_denied_view_ids(self, _label: str, deny: bool):
        from posthog.hogql.parser import parse_select

        if deny:
            self._create_ac(
                resource="warehouse_view",
                resource_id=str(self.denied_view.id),
                access_level="none",
                member=self._membership(),
            )

        database = Database.create_for(team=self.team, user=self.user)
        context = HogQLContext(
            team_id=self.team.pk, team=self.team, user=self.user, database=database, enable_select_queries=True
        )
        prepared = prepare_ast_for_printing(
            parse_select("SELECT saved_query_ids FROM query_log"), context=context, dialect="clickhouse"
        )
        assert prepared is not None
        sql = print_prepared_ast(prepared, context=context, dialect="clickhouse")

        printed_values = list(context.values.values())
        assert (str(self.denied_view.id) in printed_values) is deny
        assert str(self.allowed_view.id) not in printed_values
        assert ("arrayFilter" in sql) is deny

    def _materialize(self, view):
        """Attach a same-named backing DataWarehouseTable to a saved query, mirroring materialization."""
        from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

        credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
        backing_table = DataWarehouseTable.objects.create(
            name=view.name,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            team=self.team,
            credential=credential,
            url_pattern=view.url_pattern,
            columns={"id": "String"},
        )
        view.table = backing_table
        view.is_materialized = True
        view.save(update_fields=["table", "is_materialized"])
        return backing_table

    @parameterized.expand([("view", False), ("materialized", True)])
    def test_denied_model_is_refused_under_both_names(self, _name: str, materialized: bool):
        from posthog.hogql.query import execute_hogql_query

        if materialized:
            self._materialize(self.denied_view)
        self._create_ac(
            resource="warehouse_view",
            resource_id=str(self.denied_view.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user)

        for name in ("denied_view", "models.denied_view"):
            with self.assertRaises(TableAccessDeniedError):
                database.get_table(name)
            assert database.is_table_access_denied(name)
        assert database.has_table("models.allowed_view")

        response = execute_hogql_query(
            "SELECT table_name FROM system.information_schema.tables WHERE table_name LIKE '%_view'",
            team=self.team,
            user=self.user,
        )
        listed = {row[0] for row in response.results or []}
        assert "allowed_view" in listed
        assert not {"denied_view", "models.denied_view", "models.allowed_view"} & listed

    def test_a_denied_stored_models_name_is_not_taken_over_by_a_derived_slot(self):
        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

        stored = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="models.arr",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="arr",
            query={"kind": "HogQLQuery", "query": "SELECT 2 AS id"},
            columns={"id": "String"},
        )
        self._create_ac(
            resource="warehouse_view",
            resource_id=str(stored.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user)

        with self.assertRaises(TableAccessDeniedError):
            database.get_table("models.arr")
        assert database.has_table("arr")

    @parameterized.expand(
        [
            ("stored_name_denied", "models.allowed_view", "allowed_view"),
            ("derived_name_denied", "allowed_view", "models.allowed_view"),
        ]
    )
    def test_a_stored_models_name_keeps_its_own_access(self, _name: str, denied_name: str, allowed_name: str):
        # A model stored as `models.<x>` and a model stored as `<x>` both claim `models.<x>`. The stored
        # row owns it, so denying either one must not change what the other name answers.
        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

        views = {
            view.name: view
            for view in [
                self.allowed_view,
                DataWarehouseSavedQuery.objects.create(
                    team=self.team,
                    name="models.allowed_view",
                    query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
                    columns={"id": "String"},
                ),
            ]
        }
        self._create_ac(
            resource="warehouse_view",
            resource_id=str(views[denied_name].id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user)

        with self.assertRaises(TableAccessDeniedError):
            database.get_table(denied_name)
        assert database.is_table_access_denied(denied_name)
        assert not database.is_table_access_denied(allowed_name)
        assert cast(SavedQuery, database.get_table(allowed_name)).id == str(views[allowed_name].id)

    def test_denied_materialized_view_also_blocks_backing_table(self):
        # A materialized view's backing table shares the view's name. Denying the view must not leave
        # the backing table queryable under that name.
        backing_table = self._materialize(self.denied_view)

        self._create_ac(
            resource="warehouse_view",
            resource_id=str(self.denied_view.id),
            access_level="none",
            member=self._membership(),
        )

        database = Database.create_for(team=self.team, user=self.user)

        assert "denied_view" in database._denied_tables
        # The backing table is excluded from the schema build, so the view owns the name and its
        # denial is authoritative - the name must not resolve to the backing table.
        assert not database.has_table("denied_view")
        assert backing_table.name == "denied_view"

        with self.assertRaises(TableAccessDeniedError):
            database.get_table("denied_view")

    def test_allowed_materialized_view_still_resolves(self):
        # The backing table is excluded, but the view node still exposes the name (and reads the
        # materialized data via hogql_definition), so an allowed materialized view stays queryable.
        self._materialize(self.allowed_view)

        database = Database.create_for(team=self.team, user=self.user)

        assert "allowed_view" not in database._denied_tables
        assert database.has_table("allowed_view")


JOIN_CONDITION_LOGS_SUBQUERY = (
    "select count() from events e join persons p on e.person_id = p.id "
    "and p.id in (select toUUIDOrNull(body) from logs)"
)


EVENTS_QUERY_LOGS_SUBQUERY = {
    "kind": "EventsQuery",
    "select": ["event", "(SELECT groupArray(body) FROM (SELECT body FROM logs LIMIT 5))"],
}


def _hogql(sql: str) -> dict:
    return {"kind": "HogQLQuery", "query": sql}


class TestProductTableAccessLevels(BaseTest):
    TABLES_BY_RESOURCE = {
        "logs": [
            "logs",
            "log_attributes",
            "posthog.logs",
            "posthog.log_attributes",
            "posthog.logs_volume_buckets",
            "posthog.logs_pattern_buckets",
            "logs_kafka_metrics",
            "posthog.logs_kafka_metrics",
        ],
        "tracing": ["posthog.trace_spans", "posthog.trace_attributes", "posthog.trace_spans_kafka_metrics"],
        "metrics": [
            "posthog.metrics",
            "posthog.metric_samples",
            "posthog.metric_names",
            "posthog.metric_series",
            "posthog.metric_attributes",
            "posthog.metrics_kafka_metrics",
        ],
    }

    def setUp(self):
        super().setUp()
        from posthog.constants import AvailableFeature

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

    def _set_access(self, resource: str, access_level: str, membership_level: OrganizationMembership.Level) -> None:
        from products.access_control.backend.models.access_control import AccessControl

        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=membership_level
        )
        AccessControl.objects.create(team=self.team, resource=resource, access_level=access_level)

    @parameterized.expand(
        [
            ("logs_none", "logs", "none", OrganizationMembership.Level.MEMBER, True, True),
            ("tracing_none", "tracing", "none", OrganizationMembership.Level.MEMBER, True, True),
            ("metrics_none", "metrics", "none", OrganizationMembership.Level.MEMBER, True, True),
            ("logs_viewer", "logs", "viewer", OrganizationMembership.Level.MEMBER, True, False),
            ("logs_none_org_admin", "logs", "none", OrganizationMembership.Level.ADMIN, True, False),
            ("logs_none_without_user", "logs", "none", OrganizationMembership.Level.MEMBER, False, False),
        ]
    )
    def test_product_tables_follow_the_product_access_level(
        self,
        _name: str,
        resource: str,
        access_level: str,
        membership_level: OrganizationMembership.Level,
        with_user: bool,
        expected_denied: bool,
    ) -> None:
        self._set_access(resource, access_level, membership_level)

        database = Database.create_for(team=self.team, user=self.user if with_user else None)

        for table_resource, table_names in self.TABLES_BY_RESOURCE.items():
            for table_name in table_names:
                if expected_denied and table_resource == resource:
                    with self.assertRaises(TableAccessDeniedError):
                        database.get_table(table_name)
                else:
                    database.get_table(table_name)

    def test_sql_query_on_logs_requires_logs_access(self) -> None:
        from posthog.hogql.query import execute_hogql_query

        self._set_access("logs", "none", OrganizationMembership.Level.MEMBER)

        with self.assertRaises(TableAccessDeniedError) as cm:
            execute_hogql_query(query="SELECT count() FROM logs", team=self.team, user=self.user)
        assert cm.exception.table_name == "logs"

    @parameterized.expand(
        [
            ("logs_none", "logs", "none", _hogql("select * from logs limit 1"), True),
            ("logs_viewer", "logs", "viewer", _hogql("select * from logs limit 1"), False),
            ("tracing_none", "tracing", "none", _hogql("select * from posthog.trace_spans limit 1"), True),
            ("metrics_none", "metrics", "none", _hogql("select * from posthog.metric_samples limit 1"), True),
            # The key never depends on which tables the query reads, so no route to a product table escapes it.
            (
                "logs_none_cte_named_logs",
                "logs",
                "none",
                _hogql("with logs as (select * from logs) select * from logs"),
                True,
            ),
            ("logs_none_join_condition_subquery", "logs", "none", _hogql(JOIN_CONDITION_LOGS_SUBQUERY), True),
            ("logs_none_structured_query_subquery", "logs", "none", EVENTS_QUERY_LOGS_SUBQUERY, True),
            ("logs_none_events_only", "logs", "none", _hogql("select event from events limit 1"), True),
        ]
    )
    def test_product_access_level_is_part_of_the_query_cache_key(
        self, _label: str, resource: str, access_level: str, query: dict, denied: bool
    ) -> None:
        from posthog.hogql_queries.query_runner import get_query_runner

        self._set_access(resource, access_level, OrganizationMembership.Level.MEMBER)
        runner = get_query_runner(query, self.team, user=self.user)
        payload = runner.get_cache_payload()

        assert (resource in (payload.get("restricted_product_resources") or [])) is denied
        # A stored async result names the products its submitter could read, which its reader then needs.
        assert (f"product-access:{resource}" in (runner.async_query_status_labels(self.user) or [])) is not denied

    def test_a_submitter_with_no_product_access_still_labels_the_result(self) -> None:
        from posthog.hogql_queries.query_runner import get_query_runner

        for resource in ("logs", "tracing", "metrics"):
            self._set_access(resource, "none", OrganizationMembership.Level.MEMBER)
        runner = get_query_runner(_hogql("select event from events limit 1"), self.team, user=self.user)
        labels = runner.async_query_status_labels(self.user) or []

        assert "product-access:none" in labels
        assert not any(
            label in labels for label in ("product-access:logs", "product-access:tracing", "product-access:metrics")
        )
