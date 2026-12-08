from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.schema import (
    AccountsQuery,
    AccountsTableQuery,
    ActorsQuery,
    DataWarehouseNode,
    EntityType,
    EventsNode,
    EventsQuery,
    FunnelsDataWarehouseNode,
    HogQLQuery,
    InsightActorsQuery,
    LifecycleDataWarehouseNode,
    MarketingAnalyticsRecommendationsQuery,
    MarketingAnalyticsSearchQuery,
    RetentionEntity,
    RetentionFilter,
    RetentionQuery,
    SessionsQuery,
    TrendsQuery,
)

from posthog.hogql.database.database import get_data_warehouse_table_name
from posthog.hogql.database.models import Table
from posthog.hogql.database.schema.system import SystemTables
from posthog.hogql.parser import parse_select

from posthog.hogql_queries.access_controlled_resources import (
    _TRANSITIVE_SYSTEM_TABLE_SCOPES,
    _references_data_warehouse,
    definitions_scan,
    queried_access_controlled_resources,
    shared_warehouse_lookups,
)

from products.access_control.backend.facade.user_access_control import RESOURCE_FALLBACK_MAP
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


class TestQueriedAccessControlledResources(BaseTest):
    def _create_warehouse_table(self, name: str) -> DataWarehouseTable:
        return DataWarehouseTable.objects.create(
            name=name,
            format="Parquet",
            team=self.team,
            url_pattern="https://bucket.s3/data/*",
            columns={},
        )

    @staticmethod
    def _dw_node() -> DataWarehouseNode:
        return DataWarehouseNode(
            id="some_dw_table",
            id_field="id",
            distinct_id_field="distinct_id",
            table_name="some_dw_table",
            timestamp_field="timestamp",
        )

    @staticmethod
    def _dw_retention_entity() -> RetentionEntity:
        return RetentionEntity(
            id="some_dw_table",
            type=EntityType.DATA_WAREHOUSE,
            table_name="some_dw_table",
            timestamp_field="timestamp",
            aggregation_target_field="person_id",
        )

    @parameterized.expand(
        [
            ("system_table", "select * from system.notebooks", {"notebook"}),
            ("through_subquery", "select * from (select * from system.notebooks)", {"notebook"}),
            ("through_cte_body", "with n as (select 1 from system.notebooks) select * from n", {"notebook"}),
            ("multiple", "select 1 from system.notebooks, system.surveys", {"notebook", "survey"}),
            ("in_cohort", "select id from persons where id in cohort 1", {"cohort"}),
            ("cohort_function", "select id from persons where id in cohort(1)", {"cohort"}),
            ("cohort_membership_table", "select person_id from static_cohort_people", {"cohort"}),
            ("escaped_membership_table", "select person_id from `static_co\\0hort_people`", {"cohort"}),
            ("escaped_cohort_function", "select id from persons where id in `co\\0hort`(1)", {"cohort"}),
            (
                "account_email_threads_lazy_join",
                "select accounts.email_threads.count from system.accounts as accounts",
                {"account", "ticket"},
            ),
            (
                "account_support_tickets_lazy_join",
                "select support_tickets.recent from system.accounts",
                {"account", "ticket"},
            ),
            ("account_non_communication_lazy_join", "select meetings.count from system.accounts", {"account"}),
            # Activity-log rows for canvases and v2 boards are limited to the ones the caller may read, so
            # the rows follow the caller's canvas and dashboard grants as well as their activity-log access.
            ("activity_logs", "select * from system.activity_logs", {"activity_log", "canvas", "dashboard"}),
            ("account_tagged_items", "select * from system._account_tagged_items", {"account"}),
            ("account_resource_notebooks", "select * from system._account_resource_notebooks", {"account"}),
            ("ticket_tagged_items", "select * from system._ticket_tagged_items", {"ticket"}),
            ("ticket_assignments", "select * from system._ticket_assignments", {"ticket"}),
            ("ticket_assignee_roles", "select * from system._ticket_assignee_roles", {"ticket"}),
            ("task_public_channels", "select * from system._task_public_channels", {"task"}),
            ("task_public_slack_tasks", "select * from system._task_public_slack_tasks", {"task"}),
            ("customer_tasks", "select * from system.customer_tasks", {"customer_task", "account"}),
            ("no_access_controlled_table", "select 1", set()),
            ("events_table", "select * from events", set()),
            # Catalog-enriched information_schema tables partition the cache by data_catalog access AND
            # by warehouse object access (their rows are hidden per-object via _catalog_table_visible),
            # so an allowed user's cached certification/reasoning/evidence rows can't leak to
            # a user with less data_catalog OR warehouse access on a cache hit.
            (
                "information_schema_tables",
                "select certification from system.information_schema.tables",
                {"data_catalog", "external_data_source", "warehouse_table", "warehouse_view"},
            ),
            (
                "information_schema_relationships",
                "select reasoning from system.information_schema.relationships",
                {"data_catalog", "external_data_source", "warehouse_table", "warehouse_view"},
            ),
            (
                "information_schema_metrics",
                "select name from system.information_schema.metrics",
                {"data_catalog", "external_data_source", "warehouse_table", "warehouse_view"},
            ),
            (
                "information_schema_certifications",
                "select notes from system.information_schema.certifications",
                {"data_catalog", "external_data_source", "warehouse_table", "warehouse_view"},
            ),
            (
                "information_schema_relationship_proposals",
                "select reasoning from system.information_schema.relationship_proposals",
                {"data_catalog", "external_data_source", "warehouse_table", "warehouse_view"},
            ),
            # The data-quality information_schema tables partition on warehouse object access, which is
            # what their loaders gate on, and their rows are hidden per-object via the caller's denied
            # tables — so an allowed user's cached check configs / run counts can't leak to a user with
            # less warehouse access on a cache hit.
            (
                "information_schema_data_quality_checks",
                "select config from system.information_schema.data_quality_checks",
                {"data_catalog", "external_data_source", "warehouse_table", "warehouse_view"},
            ),
            (
                "information_schema_data_quality_check_runs",
                "select failed_row_count from system.information_schema.data_quality_check_runs",
                {"data_catalog", "external_data_source", "warehouse_table", "warehouse_view"},
            ),
            (
                "information_schema_data_quality_health",
                "select health from system.information_schema.data_quality_health",
                {"data_catalog", "external_data_source", "warehouse_table", "warehouse_view"},
            ),
            # The plain schema tables expose no catalog-gated data, so they don't partition on it.
            ("information_schema_columns", "select * from system.information_schema.columns", set()),
        ]
    )
    def test_hogql_query_system_scopes(self, _name, sql, expected):
        assert queried_access_controlled_resources(HogQLQuery(query=sql), self.team) == expected

    def test_unparseable_hogql_fails_closed(self):
        assert queried_access_controlled_resources(HogQLQuery(query="select from from"), self.team) is None

    def test_connection_query_partitions_on_source_and_warehouse_scopes(self):
        # A connection query reads virtual tables named by ExternalDataSchema.name, which the
        # warehouse-table name lookup can't match — without these scopes a user denied the source
        # (or its backing table) would replay an allowed user's cached upstream rows.
        query = HogQLQuery(query="select * from public.users", connectionId="00000000-0000-0000-0000-000000000001")
        assert queried_access_controlled_resources(query, self.team) == {"external_data_source", "warehouse_table"}

    @parameterized.expand(
        [
            ("plain", {}),
            (
                "regex",
                {
                    "properties": [
                        {"type": "event", "key": "$pathname", "operator": "regex", "value": "^/checkout(/.*)?$"}
                    ]
                },
            ),
            (
                "escaped_regex",
                {
                    "properties": [
                        {"type": "event", "key": "$pathname", "operator": "regex", "value": "^/checkout\\.html$"}
                    ]
                },
            ),
            ("metadata", {"tags": {"name": "("}}),
            ("disabled_saved_selection", {"filterTestAccounts": False}),
            ("saved_regex", {"filterTestAccounts": True}),
        ]
    )
    def test_structured_query_reads_no_system_table(self, _name, fields):
        if _name == "disabled_saved_selection":
            self.team.test_account_filters = [{"type": "hogql", "key": "matchesInsight('{}')"}]
        elif _name == "saved_regex":
            self.team.test_account_filters = [
                {"type": "event", "key": "$pathname", "operator": "regex", "value": "^/checkout(/.*)?$"}
            ]
        query = TrendsQuery.model_validate(
            {"kind": "TrendsQuery", "series": [{"kind": "EventsNode", "event": "$pageview"}], **fields}
        )
        assert queried_access_controlled_resources(query, self.team) == set()

    @parameterized.expand(
        [
            ("cohort_property", {"properties": [{"type": "cohort", "key": "id", "value": 1}]}, []),
            ("cohort_breakdown", {"breakdownFilter": {"breakdown_type": "cohort", "breakdown": [1]}}, []),
            ("action_series", {"series": [{"kind": "ActionsNode", "id": 1}]}, []),
            (
                "behavioral_action_filter",
                {
                    "properties": [
                        {
                            "type": "behavioral",
                            "key": "1",
                            "value": "performed_event",
                            "event_type": "actions",
                            "time_value": 30,
                            "time_interval": "day",
                        }
                    ]
                },
                [],
            ),
            ("test_account_cohort", {"filterTestAccounts": True}, [{"type": "cohort", "key": "id", "value": 1}]),
        ]
    )
    def test_structured_query_that_may_read_a_cohort_partitions_on_cohort(self, _name, fields, test_account_filters):
        self.team.test_account_filters = test_account_filters
        query = TrendsQuery.model_validate(
            {"kind": "TrendsQuery", "series": [{"kind": "EventsNode", "event": "$pageview"}], **fields}
        )
        assert queried_access_controlled_resources(query, self.team) == {"cohort"}

    @parameterized.expand(
        [
            ("events", EventsQuery(select=["*"], actionId=1)),
            ("sessions", SessionsQuery(select=["*"], actionId=1)),
        ]
    )
    def test_query_naming_a_saved_action_partitions_on_cohort(
        self, _name: str, query: EventsQuery | SessionsQuery
    ) -> None:
        assert queried_access_controlled_resources(query, self.team) == {"cohort"}

    def test_accounts_table_query_partitions_on_account_access(self):
        assert queried_access_controlled_resources(AccountsTableQuery(columns=[], filters=[]), self.team) == {"account"}

    @parameterized.expand(
        [
            ("select", {"select": ["email_threads.count"]}),
            ("metric", {"metrics": ["sum(support_tickets.count)"]}),
            ("filter", {"filterExpression": "email_threads.count > 0"}),
            ("order", {"orderBy": ["support_tickets.count"]}),
        ]
    )
    def test_accounts_query_communication_fields_require_ticket_access(self, _name, query_kwargs):
        assert queried_access_controlled_resources(AccountsQuery(**query_kwargs), self.team) == {"account", "ticket"}

    def test_structured_query_with_data_warehouse_series(self):
        query = TrendsQuery(series=[EventsNode(event="$pageview"), self._dw_node()])
        assert queried_access_controlled_resources(query, self.team) == {
            "cohort",
            "external_data_source",
            "warehouse_table",
            "warehouse_view",
        }

    def test_nested_data_warehouse_node_is_detected(self):
        # The node is two levels deep (actors query -> source insight -> series), so a shallow
        # series-only check would miss it; the recursive walk must catch it (else the cache leaks).
        query = InsightActorsQuery(source=TrendsQuery(series=[self._dw_node()]))
        assert queried_access_controlled_resources(query, self.team) == {
            "cohort",
            "external_data_source",
            "warehouse_table",
            "warehouse_view",
        }

    @parameterized.expand(["targetEntity", "returningEntity"])
    def test_retention_query_with_data_warehouse_entity(self, entity_field):
        # Retention reads warehouse tables through RetentionEntity rather than a DataWarehouseNode; missing
        # it here would serve an allowed user's cached warehouse rows to a denied user on a cache hit.
        query = RetentionQuery(retentionFilter=RetentionFilter(**{entity_field: self._dw_retention_entity()}))
        assert queried_access_controlled_resources(query, self.team) == {
            "cohort",
            "warehouse_table",
            "warehouse_view",
            "external_data_source",
        }

    def test_retention_query_without_data_warehouse_entity(self):
        query = RetentionQuery(
            retentionFilter=RetentionFilter(
                targetEntity=RetentionEntity(id="$pageview", type=EntityType.EVENTS),
                returningEntity=RetentionEntity(id="$pageview", type=EntityType.EVENTS),
            )
        )
        assert queried_access_controlled_resources(query, self.team) == set()

    @parameterized.expand(
        [
            ("recommendations_without_sources", MarketingAnalyticsRecommendationsQuery(), True),
            ("recommendations_with_empty_sources", MarketingAnalyticsRecommendationsQuery(sources=[]), False),
            ("search_with_empty_sources", MarketingAnalyticsSearchQuery(sources=[]), False),
        ]
    )
    def test_marketing_queries_partition_on_warehouse_scopes(self, _name, query, reads_warehouse):
        scopes = queried_access_controlled_resources(query, self.team)
        assert scopes is not None
        assert ({"warehouse_table", "warehouse_view"} <= scopes) is reads_warehouse

    def test_references_data_warehouse_covers_all_variants_and_nesting(self):
        variants = [
            DataWarehouseNode(id="t", id_field="id", distinct_id_field="d", table_name="t", timestamp_field="ts"),
            FunnelsDataWarehouseNode(
                id="t", id_field="id", aggregation_target_field="x", table_name="t", timestamp_field="ts"
            ),
            LifecycleDataWarehouseNode(
                id="t", aggregation_target_field="x", created_at_field="c", table_name="t", timestamp_field="ts"
            ),
        ]
        for node in variants:
            assert _references_data_warehouse(node) is True
            assert _references_data_warehouse([node]) is True  # nested in a list
            assert _references_data_warehouse({"a": {"b": [node]}}) is True  # nested in dicts/lists
        assert _references_data_warehouse(EventsNode(event="$pageview")) is False
        assert _references_data_warehouse(TrendsQuery(series=[EventsNode(event="$pageview")])) is False

    def test_warehouse_table_scope(self):
        self._create_warehouse_table("my_warehouse_table")
        result = queried_access_controlled_resources(HogQLQuery(query="select * from my_warehouse_table"), self.team)
        assert result == {"external_data_source", "warehouse_table"}

    @parameterized.expand(
        [
            ("raw_name", "stripe_customers", "stripe_customers"),
            ("prefixed_name", "stripe_customers", "stripe.myprefix.customers"),
            # Python lowercases "İ" to "i" plus a combining dot, which Postgres UPPER does not map back.
            ("prefixed_non_ascii_name", "stripe_İnvoices", "`stripe.myprefix.i̇nvoices`"),
            # Python lowercases the Kelvin sign to ASCII "k", which Postgres UPPER does not match.
            ("prefixed_kelvin_sign_name", "stripe_\u212austomers", "stripe.myprefix.kustomers"),
        ]
    )
    def test_external_warehouse_table_matched_by_either_name(self, _name, table_name, queried_name):
        # External tables are queryable under BOTH their raw name and the prefixed
        # source_type.prefix.table key. A user denied the table could otherwise query the unmatched
        # form and be served an allowed user's cached rows.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="s",
            connection_id="c",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="myprefix",
        )
        table = self._create_warehouse_table(table_name)
        table.external_data_source = source
        table.save()

        # The two queryable names genuinely diverge, so matching only the prefixed form left a gap.
        assert get_data_warehouse_table_name(source, table.name) != table.name

        result = queried_access_controlled_resources(HogQLQuery(query=f"select * from {queried_name}"), self.team)
        assert result == {"external_data_source", "warehouse_table"}

    def test_definitions_that_read_cohort_membership_partition_on_cohort(self):
        view_query = {"kind": "HogQLQuery", "query": "select person_id from static_cohort_people"}
        DataWarehouseSavedQuery.objects.create(team=self.team, name="member_view", query=view_query)
        DataWarehouseSavedQuery.objects.create(
            team=self.team, name="outer_view", query={"kind": "HogQLQuery", "query": "select * from member_view"}
        )
        persons = HogQLQuery(query="select id from persons")
        nested_view_read = ActorsQuery(source=HogQLQuery(query="select person_id from outer_view"))
        assert queried_access_controlled_resources(persons, self.team) == set()

        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="id",
            joining_table_name="outer_view",
            joining_table_key="person_id",
            field_name="members",
        )
        assert queried_access_controlled_resources(persons, self.team) == {"cohort"}

        DataWarehouseJoin.objects.all().delete()
        DataWarehouseExpression.objects.unscoped().create(
            team=self.team, table_name="persons", field_name="in_audience", expression="id IN COHORT 1"
        )
        assert queried_access_controlled_resources(persons, self.team) == {"cohort"}

        DataWarehouseExpression.objects.unscoped().all().delete()
        scopes = queried_access_controlled_resources(nested_view_read, self.team)
        assert scopes is not None and "cohort" in scopes

    @parameterized.expand(
        [
            ("target", {"joining_table_name": "static_cohort_people"}),
            ("source_key", {"source_table_key": "if(id IN COHORT 1, id, null)"}),
            ("joining_key", {"joining_table_key": "if(person_id IN COHORT 1, person_id, null)"}),
            ("configuration", {"configuration": {"experiments_timestamp_key": "if(person_id IN COHORT 1, 1, 0)"}}),
        ]
    )
    def test_join_that_reads_cohort_membership_partitions_on_cohort(self, _name: str, overrides: dict) -> None:
        DataWarehouseJoin.objects.create(
            team=self.team,
            field_name="audience",
            **{
                "source_table_name": "persons",
                "source_table_key": "id",
                "joining_table_name": "events",
                "joining_table_key": "person_id",
                **overrides,
            },
        )
        assert queried_access_controlled_resources(HogQLQuery(query="select id from persons"), self.team) == {"cohort"}

    @parameterized.expand(
        [("cohort_query", "select id from persons where id in cohort 1"), ("plain_query", "select id from persons")]
    )
    def test_definition_with_insight_selection_partitions_on_every_scope(self, _name: str, query: str) -> None:
        DataWarehouseExpression.objects.unscoped().create(
            team=self.team, table_name="events", field_name="in_selection", expression="matchesInsight('{}')"
        )
        assert queried_access_controlled_resources(HogQLQuery(query=query), self.team) is None

    @parameterized.expand(
        [
            ("expression", "<EventsQuery select={['count()']} />"),
            ("nested_in_call", "length(toString(<EventsQuery select={['count()']} />))"),
        ]
    )
    def test_definition_with_query_tag_partitions_on_every_scope(self, _name: str, expression: str) -> None:
        DataWarehouseExpression.objects.unscoped().create(
            team=self.team, table_name="events", field_name="tagged", expression=expression
        )
        assert queried_access_controlled_resources(HogQLQuery(query="select id from persons"), self.team) is None

    def test_editing_a_cohort_reading_definition_changes_the_definitions_digest(self) -> None:
        expression = DataWarehouseExpression.objects.unscoped().create(
            team=self.team, table_name="events", field_name="in_group", expression="person_id IN COHORT 1"
        )
        before = definitions_scan(self.team).digest
        expression.expression = "person_id IN COHORT 2"
        expression.save()
        edited = definitions_scan(self.team).digest
        expression.expression = "1"
        expression.save()
        assert before and edited and before != edited
        assert definitions_scan(self.team).digest is None

    def test_deeply_nested_definition_metadata_does_not_break_the_scan(self):
        nested: dict = {}
        for _ in range(900):
            nested = {"n": nested}
        DataWarehouseSavedQuery.objects.create(
            team=self.team, name="deep_view", query={"kind": "HogQLQuery", "query": "select 1", "metadata": nested}
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="id",
            joining_table_name="events",
            joining_table_key="person_id",
            field_name="deep_link",
            configuration={"metadata": nested},
        )
        assert queried_access_controlled_resources(HogQLQuery(query="select id from persons"), self.team) == set()

    def test_expression_reading_a_membership_view_partitions_on_cohort(self):
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="audience",
            query={"kind": "HogQLQuery", "query": "select person_id from static_cohort_people"},
        )
        DataWarehouseExpression.objects.unscoped().create(
            team=self.team,
            table_name="persons",
            field_name="audience_size",
            expression="(select count() from audience)",
        )
        assert queried_access_controlled_resources(HogQLQuery(query="select id from persons"), self.team) == {"cohort"}

    def test_child_team_reads_its_parent_teams_expressions(self):
        from posthog.models import Team

        child = Team.objects.create(organization=self.organization, parent_team=self.team)
        DataWarehouseExpression.objects.unscoped().create(
            team=self.team, table_name="persons", field_name="in_audience", expression="id IN COHORT 1"
        )
        assert queried_access_controlled_resources(HogQLQuery(query="select id from persons"), child) == {"cohort"}

    def test_warehouse_view_scope(self):
        DataWarehouseSavedQuery.objects.create(
            team=self.team, name="my_warehouse_view", query={"kind": "HogQLQuery", "query": "select 1 as a"}
        )
        result = queried_access_controlled_resources(HogQLQuery(query="select * from my_warehouse_view"), self.team)
        # warehouse_table is included too: a non-materialized view reads underlying tables, and a cache
        # hit skips that resolution, so the user's table denials must partition the key.
        assert result == {"warehouse_view", "warehouse_table", "external_data_source"}

    @parameterized.expand(
        [
            (
                "system table behind two views",
                {"notebook_view": "select * from system.notebooks", "outer_view": "select * from notebook_view"},
                "select * from outer_view",
                {"warehouse_view", "warehouse_table", "external_data_source", "notebook"},
            ),
            (
                "views that reference each other",
                {"view_a": "select * from view_b", "view_b": "select * from view_a"},
                "select * from view_a",
                {"warehouse_view", "warehouse_table", "external_data_source"},
            ),
            (
                # A model is queryable as `models.<stored name>` too. That read must carry the same
                # scopes, or a denied user is served an allowed user's cached rows on a hit.
                "model read through the models root",
                {"notebook_view": "select * from system.notebooks"},
                "select * from models.notebook_view",
                {"warehouse_view", "warehouse_table", "external_data_source", "notebook"},
            ),
            (
                # A stored `models.x` row keeps the name, so the derived slot of `x` must not answer for it.
                "stored models name wins over the derived one",
                {"revenue": "select * from system.notebooks", "models.revenue": "select 1 as a"},
                "select * from models.revenue",
                {"warehouse_view", "warehouse_table", "external_data_source"},
            ),
        ]
    )
    def test_view_definitions_are_walked(self, _name, views, sql, expected):
        for name, definition in views.items():
            DataWarehouseSavedQuery.objects.create(
                team=self.team, name=name, query={"kind": "HogQLQuery", "query": definition}
            )
        assert queried_access_controlled_resources(HogQLQuery(query=sql), self.team) == expected

    @parameterized.expand(
        [
            ("endpoint", DataWarehouseSavedQuery.Origin.ENDPOINT),
            ("managed_viewset", DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET),
        ]
    )
    def test_machine_origin_view_gets_no_models_root_read(self, _name, origin):
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="machine_view",
            origin=origin,
            query={"kind": "HogQLQuery", "query": "select * from system.notebooks"},
        )
        # These rows get no `models.` slot in the schema, so the name reads nothing and partitions on nothing.
        assert (
            queried_access_controlled_resources(HogQLQuery(query="select * from models.machine_view"), self.team)
            == set()
        )

    def test_view_fan_out_does_not_scale_queries(self) -> None:
        # Views that share a base view must each be walked once, so six of them cost the same queries as two.
        def _cost(fan_out: int) -> tuple[int, int]:
            DataWarehouseSavedQuery.objects.create(
                team=self.team,
                name=f"base_view_{fan_out}",
                query={"kind": "HogQLQuery", "query": "select * from system.notebooks"},
            )
            view_names = [f"view_{fan_out}_{i}" for i in range(fan_out)]
            for name in view_names:
                DataWarehouseSavedQuery.objects.create(
                    team=self.team,
                    name=name,
                    query={"kind": "HogQLQuery", "query": f"select * from base_view_{fan_out}"},
                )
            query = HogQLQuery(query=f"select * from {', '.join(view_names)}")
            with (
                CaptureQueriesContext(connection) as ctx,
                patch("posthog.hogql.parser.parse_select", wraps=parse_select) as parse_spy,
            ):
                assert queried_access_controlled_resources(query, self.team) == {
                    "warehouse_view",
                    "warehouse_table",
                    "external_data_source",
                    "notebook",
                }
            return len(ctx.captured_queries), parse_spy.call_count

        (queries_6, parses_6), (queries_2, parses_2) = _cost(6), _cost(2)
        assert queries_6 == queries_2
        # Each added view costs one parse. A base view walked again for each parent would cost two.
        assert parses_6 - parses_2 == 4

    def test_shared_lookups_reuse_names_but_walk_each_querys_views(self) -> None:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="notebook_view",
            query={"kind": "HogQLQuery", "query": "select * from system.notebooks"},
        )
        expected = {"warehouse_view", "warehouse_table", "external_data_source", "notebook"}

        with shared_warehouse_lookups():
            first = queried_access_controlled_resources(HogQLQuery(query="select * from notebook_view"), self.team)
            with CaptureQueriesContext(connection) as ctx:
                second = queried_access_controlled_resources(
                    HogQLQuery(query="select count() from notebook_view"), self.team
                )

        assert first == expected
        assert second == expected
        assert len(ctx.captured_queries) == 0

    def test_warehouse_and_system_scopes_combined(self):
        self._create_warehouse_table("my_warehouse_table")
        result = queried_access_controlled_resources(
            HogQLQuery(query="select 1 from my_warehouse_table, system.notebooks"), self.team
        )
        assert result == {"warehouse_table", "notebook", "external_data_source"}

    def test_bypassed_scope_drops_only_its_own_fallback_parent(self):
        # The map has a single entry, so a second one is patched in: a principal that bypasses one child's
        # access control must still partition on the fallback parent of a child it does not bypass.
        self._create_warehouse_table("my_warehouse_table")
        query = HogQLQuery(query="select 1 from my_warehouse_table, system.notebooks")
        with patch.dict(RESOURCE_FALLBACK_MAP, {"notebook": "dashboard"}):
            result = queried_access_controlled_resources(
                query, self.team, bypassed_scopes=frozenset({"warehouse_table"})
            )
        assert result == {"notebook", "dashboard"}

    def test_catalog_fetch_loads_only_name_fields(self):
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="s",
            connection_id="c",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="myprefix",
        )
        table = self._create_warehouse_table("stripe_customers")
        table.external_data_source = source
        table.save()

        query = HogQLQuery(query="select * from stripe_customers")
        # One query each for tables, views, saved expressions and view links. A fifth means either the .only() field list no
        # longer covers what get_data_warehouse_table_name reads (rows silently defer-load per
        # row) or the default manager's externaldataschema_set prefetch leaked back in.
        with self.assertNumQueries(4):
            assert queried_access_controlled_resources(query, self.team) == {"external_data_source", "warehouse_table"}

    def test_warehouse_table_of_another_team_not_matched(self):
        from posthog.models import Team

        other_team = Team.objects.create(organization=self.organization)
        DataWarehouseTable.objects.create(
            name="other_team_table",
            format="Parquet",
            team=other_team,
            url_pattern="https://bucket.s3/data/*",
            columns={},
        )
        # A name that resolves to a warehouse table in a different team must not grant the scope here.
        result = queried_access_controlled_resources(HogQLQuery(query="select * from other_team_table"), self.team)
        assert result == set()


class TestHiddenSystemTableCachePartitioning(SimpleTestCase):
    def test_every_hidden_system_table_partitions_the_cache(self) -> None:
        unpartitioned = sorted(
            name
            for name, node in SystemTables().children.items()
            if node.hidden
            and isinstance(node.table, Table)
            and getattr(node.table, "access_scope", None) is None
            and not _TRANSITIVE_SYSTEM_TABLE_SCOPES.get(f"system.{name}")
        )
        assert not unpartitioned, (
            f"Hidden system tables with no cache partitioning: {unpartitioned}. Declare the "
            f"`access_scope` the table's rows sit under, or add the scopes its predicates depend "
            f"on to _TRANSITIVE_SYSTEM_TABLE_SCOPES."
        )
