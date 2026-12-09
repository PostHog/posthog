import json
from collections.abc import Callable
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import Mock, patch

from parameterized import parameterized

from posthog.schema import InlineCohortCalculation

from posthog.hogql.cohort_access import reads_hidden_cohort
from posthog.hogql.context import HogQLContext
from posthog.hogql.functions.cohort import inline_cohort_query
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_ast_for_printing

from posthog.api.query_access_check import denied_query_resources
from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership
from posthog.models.scoping import team_scope

from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.models.cohort import Cohort
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin


def _hogql(sql: str, **modifiers: str) -> dict[str, Any]:
    return {"kind": "HogQLQuery", "query": sql, "modifiers": modifiers}


@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestCohortReadDetection(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        self.hidden = Cohort.objects.create(team=self.team, name="Hidden", is_static=True)
        self.visible = Cohort.objects.create(team=self.team, name="Visible", is_static=True)
        self.hidden_dynamic = Cohort.objects.create(
            team=self.team,
            name="Hidden dynamic",
            groups=[{"properties": [{"key": "name", "value": "x", "type": "person"}]}],
        )
        self.visible_dynamic = Cohort.objects.create(
            team=self.team,
            name="Visible dynamic",
            groups=[{"properties": [{"key": "name", "value": "x", "type": "person"}]}],
        )
        for cohort in (self.hidden, self.hidden_dynamic):
            AccessControl.objects.create(
                team=self.team, resource="cohort", resource_id=str(cohort.pk), access_level="none"
            )

    def _outer_cohort(self, nested: Cohort, reference_type: str = "cohort") -> Cohort:
        return Cohort.objects.create(
            team=self.team,
            name=f"Includes {nested.name}",
            groups=[{"properties": [{"key": "id", "value": nested.pk, "type": reference_type}]}],
        )

    def _read_through_membership_view(self) -> dict[str, Any]:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="membership_view",
            query={"kind": "HogQLQuery", "query": "SELECT person_id FROM static_cohort_people"},
            columns={"person_id": "String"},
        )
        return _hogql("SELECT person_id FROM membership_view")

    def _name_tied_with_readable(self, readable_ties: int = 1) -> dict[str, Any]:
        for _ in range(readable_ties):
            Cohort.objects.create(team=self.team, name="Hidden", is_static=True)
        return _hogql("SELECT id FROM persons WHERE id IN COHORT 'Hidden'")

    def _slow_outer_cohort_query(self, nested: Cohort) -> dict[str, Any]:
        return self._slow_cohort_query(self._outer_cohort(nested))

    def _slow_cohort_with_event_filter(self, hogql: str) -> dict[str, Any]:
        return self._slow_cohort_with_event_filters([{"type": "hogql", "key": hogql}])

    def _slow_cohort_with_event_filters(self, event_filters: Any, value: str = "performed_event") -> dict[str, Any]:
        outer = Cohort.objects.create(
            team=self.team,
            name="Performed a filtered pageview",
            groups=[
                {
                    "properties": [
                        {
                            "key": "$pageview",
                            "type": "behavioral",
                            "value": value,
                            "event_type": "events",
                            "time_value": 30,
                            "time_interval": "day",
                            "operator": "gte",
                            "operator_value": 1,
                            "event_filters": event_filters,
                        }
                    ]
                }
            ],
        )
        return self._slow_cohort_query(outer)

    def _slow_cohort_with_hidden_event_filter(self, leaf_kind: str, shape: str) -> dict[str, Any]:
        leaf: dict[str, Any] = (
            {"type": "hogql", "key": f"person_id IN COHORT {self.hidden.pk}"}
            if leaf_kind == "hogql_read"
            else {"type": "cohort", "key": "id", "value": self.hidden.pk}
        )
        if shape == "listed":
            return self._slow_cohort_with_event_filters([leaf])
        if shape == "json_string":
            return self._slow_cohort_with_event_filters(json.dumps([leaf]))
        if shape == "lowercase_group":
            return self._slow_cohort_with_event_filters({"type": "and", "values": [leaf]})
        if shape == "nested_behavioral":
            return self._slow_cohort_with_event_filters([self._behavioral_leaf(event_filters=[leaf])])
        group = {"type": "AND", "values": [leaf]}
        if shape == "nested_group":
            group = {"type": "OR", "values": [group]}
        return self._slow_cohort_with_event_filters(group, value="performed_event_multiple")

    def _behavioral_leaf(self, **fields: Any) -> dict[str, Any]:
        return {
            "key": "$pageview",
            "type": "behavioral",
            "value": "performed_event",
            "event_type": "events",
            "time_value": 30,
            "time_interval": "day",
            **fields,
        }

    def _event_field_reading_hidden(self, via: str) -> str:
        if via == "saved_expression":
            with team_scope(self.team.pk):
                DataWarehouseExpression.objects.create(
                    team=self.team,
                    table_name="events",
                    field_name="in_audience",
                    expression=f"person_id IN COHORT {self.hidden.pk}",
                )
            return "in_audience"
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="audience_view",
            query={
                "kind": "HogQLQuery",
                "query": f"SELECT person_id FROM static_cohort_people WHERE cohort_id = {self.hidden.pk}",
            },
            columns={"person_id": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
        )
        DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="events",
            source_table_key="person_id",
            joining_table_name="audience_view",
            joining_table_key="person_id",
            field_name="audience",
        )
        return "audience.person_id IS NOT NULL"

    def _virtual_property_reading_hidden(self, table_name: str) -> str:
        with team_scope(self.team.pk):
            DataWarehouseExpression.objects.create(
                team=self.team,
                table_name=table_name,
                field_name="$virt_audience",
                expression=f"{'person_id' if table_name == 'events' else 'id'} IN COHORT {self.hidden.pk}",
            )
        return "$virt_audience"

    def _slow_cohort_with_field_filter(self, via: str, place: str) -> dict[str, Any]:
        self._event_field_reading_hidden(via)
        leaf = {
            "type": "data_warehouse",
            "key": "in_audience" if via == "saved_expression" else "audience.person_id",
            "operator": "is_set",
        }
        if place == "an_action_step":
            return self._slow_cohort_on_action([leaf])
        return self._slow_cohort_with_event_filters([leaf])

    def _slow_cohort_on_action_with_boolean_cohort_id(self) -> dict[str, Any]:
        if not Cohort.objects.filter(pk=1).exists():
            Cohort.objects.create(pk=1, team=self.team, name="First", is_static=True)
        AccessControl.objects.get_or_create(team=self.team, resource="cohort", resource_id="1", access_level="none")
        return self._slow_cohort_on_action([{"type": "cohort", "key": "id", "value": True}])

    def _action(self, step_properties: list[dict[str, Any]]) -> Any:
        return create_action(
            team=self.team, name="Filtered pageview", steps_json=[{"event": "$pageview", "properties": step_properties}]
        )

    def _slow_cohort_on_action(
        self,
        step_properties: list[dict[str, Any]],
        action_key: Callable[[int], Any] = lambda action_id: action_id,
        *,
        as_sequence_step: bool = False,
    ) -> dict[str, Any]:
        action = self._action(step_properties)
        behavioral_filter: dict[str, Any] = {
            "key": action_key(action.id),
            "type": "behavioral",
            "value": "performed_event",
            "event_type": "actions",
            "time_value": 30,
            "time_interval": "day",
        }
        if as_sequence_step:
            behavioral_filter.update(
                key="$pageview",
                event_type="events",
                value="performed_event_sequence",
                seq_event=action_key(action.id),
                seq_event_type="actions",
                seq_time_value=1,
                seq_time_interval="day",
            )
        outer = Cohort.objects.create(
            team=self.team, name="Performed the action", groups=[{"properties": [behavioral_filter]}]
        )
        return self._slow_cohort_query(outer)

    def _slow_cohort_with_hogql_filter(self, hogql: str) -> Cohort:
        return Cohort.objects.create(
            team=self.team, name="HogQL filter", groups=[{"properties": [{"type": "hogql", "key": hogql}]}]
        )

    def _cohort_filtering_test_accounts_by_hidden(self) -> Cohort:
        self.team.test_account_filters = [
            {"type": "person", "key": self._virtual_property_reading_hidden("persons"), "operator": "is_set"}
        ]
        self.team.save()
        return Cohort.objects.create(
            team=self.team,
            name="Real users",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "AND", "values": [{"key": "name", "value": "x", "type": "person"}]}],
                },
                "filterTestAccounts": True,
            },
        )

    def _slow_cohort_query(self, outer: Cohort) -> dict[str, Any]:
        patcher = patch("posthog.hogql.functions.cohort._is_cohort_fast_enough_to_inline", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        return _hogql(f"SELECT id FROM persons WHERE id IN COHORT {outer.pk}", inlineCohortCalculation="auto")

    def _membership_read_without_cohort_restrictions(self) -> dict[str, Any]:
        AccessControl.objects.filter(team=self.team, resource="cohort").delete()
        return _hogql("SELECT person_id FROM cohort_people")

    @parameterized.expand(
        [
            (f"{reference}_{via}", via, reference, expected)
            for via in ("subquery", "leftjoin", "leftjoin_conjoined")
            for reference, expected in (("hidden", ["cohort"]), ("visible", []), ("visible_dynamic", []))
        ]
    )
    def test_in_cohort_by_id_is_denied_only_for_a_hidden_cohort(self, _name, via, reference, expected):
        cohort = getattr(self, reference)
        query = _hogql(
            f"SELECT id FROM persons WHERE id IN COHORT {cohort.pk}", inCohortVia=via, inlineCohortCalculation="off"
        )

        assert denied_query_resources(self.user, self.team, [query]) == expected

    @parameterized.expand(
        [
            ("name_of_hidden", lambda t: _hogql("SELECT id FROM persons WHERE id IN COHORT 'Hidden'"), ["cohort"]),
            ("name_tied_with_readable", lambda t: t._name_tied_with_readable(), ["cohort"]),
            ("name_tied_with_two_readable", lambda t: t._name_tied_with_readable(readable_ties=2), ["cohort"]),
            ("raw_cohort_people", lambda t: _hogql("SELECT person_id FROM raw_cohort_people"), ["cohort"]),
            ("static_cohort_people", lambda t: _hogql("SELECT person_id FROM static_cohort_people"), ["cohort"]),
            ("cohort_people", lambda t: _hogql("SELECT person_id FROM cohort_people"), ["cohort"]),
            ("view_reading_membership", lambda t: t._read_through_membership_view(), ["cohort"]),
            (
                "membership_without_cohort_restrictions",
                lambda t: t._membership_read_without_cohort_restrictions(),
                [],
            ),
            (
                "inlined_with_hidden_dynamic_nested",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t.hidden_dynamic).pk}",
                    inlineCohortCalculation="always",
                ),
                ["cohort"],
            ),
            (
                "inlined_with_hidden_static_nested",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t.hidden).pk}",
                    inlineCohortCalculation="always",
                ),
                ["cohort"],
            ),
            *[
                (
                    f"inlined_with_{nested}_nested_by_{reference_type}",
                    lambda t, nested=nested, reference_type=reference_type: _hogql(
                        f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(getattr(t, nested), reference_type).pk}",
                        inlineCohortCalculation="always",
                    ),
                    ["cohort"],
                )
                for nested, reference_type in (
                    ("hidden_dynamic", "precalculated-cohort"),
                    ("hidden_dynamic", "dynamic-cohort"),
                    ("hidden", "static-cohort"),
                )
            ],
            *[
                (
                    f"inlined_with_{nested}_two_levels_down_by_{reference_type}",
                    lambda t, nested=nested, reference_type=reference_type: _hogql(
                        f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t._outer_cohort(getattr(t, nested), reference_type)).pk}",
                        inlineCohortCalculation="always",
                    ),
                    ["cohort"],
                )
                for nested, reference_type in (("hidden_dynamic", "cohort"), ("hidden", "static-cohort"))
            ],
            (
                "inlined_with_hidden_behind_a_readable_precalculated_reference",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t._outer_cohort(t.hidden_dynamic), 'precalculated-cohort').pk}",
                    inlineCohortCalculation="always",
                ),
                [],
            ),
            (
                "inlined_with_readable_dynamic_nested",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t.visible_dynamic, 'dynamic-cohort').pk}",
                    inlineCohortCalculation="always",
                ),
                [],
            ),
            (
                "too_slow_to_inline_with_hidden_read_in_an_event_filter",
                lambda t: t._slow_cohort_with_event_filter(f"person_id IN COHORT {t.hidden.pk}"),
                ["cohort"],
            ),
            *[
                (
                    f"too_slow_to_inline_with_{leaf}_in_{shape}_event_filters",
                    lambda t, leaf=leaf, shape=shape: t._slow_cohort_with_hidden_event_filter(leaf, shape),
                    ["cohort"],
                )
                for leaf in ("hogql_read", "cohort_filter")
                for shape in (
                    "listed",
                    "json_string",
                    "lowercase_group",
                    "grouped",
                    "nested_group",
                    "nested_behavioral",
                )
            ],
            *[
                (
                    f"too_slow_to_inline_with_a_{via}_in_an_event_filter",
                    lambda t, via=via: t._slow_cohort_with_event_filter(t._event_field_reading_hidden(via)),
                    ["cohort"],
                )
                for via in ("saved_expression", "lazy_join")
            ],
            *[
                (
                    f"too_slow_to_inline_with_a_{via}_field_filter_in_{place}",
                    lambda t, via=via, place=place: t._slow_cohort_with_field_filter(via, place),
                    ["cohort"],
                )
                for via in ("saved_expression", "lazy_join")
                for place in ("an_action_step", "an_event_filter")
            ],
            *[
                (
                    f"too_slow_to_inline_with_a_virtual_{kind}_property_naming_a_saved_expression_in_an_action_step",
                    lambda t, kind=kind, table_name=table_name: t._slow_cohort_on_action(
                        [{"type": kind, "key": t._virtual_property_reading_hidden(table_name), "operator": "is_set"}]
                    ),
                    expected,
                )
                # An action step compiles against `events`, whose person join doesn't carry a `persons` saved
                # expression, so the person filter fails every reader's compile.
                for kind, table_name, expected in (("event", "events", ["cohort"]), ("person", "persons", []))
            ],
            (
                "too_slow_to_inline_with_a_virtual_person_property_naming_a_saved_expression_at_the_top_level",
                lambda t: t._slow_cohort_query(
                    Cohort.objects.create(
                        team=t.team,
                        name="Virtual person property",
                        groups=[
                            {
                                "properties": [
                                    {
                                        "type": "person",
                                        "key": t._virtual_property_reading_hidden("persons"),
                                        "operator": "is_set",
                                    }
                                ]
                            }
                        ],
                    )
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_a_person_metadata_criterion",
                lambda t: t._slow_cohort_query(
                    Cohort.objects.create(
                        team=t.team,
                        name="Created recently",
                        groups=[
                            {
                                "properties": [
                                    {
                                        "type": "person_metadata",
                                        "key": "created_at",
                                        "value": "2024-01-01",
                                        "operator": "is_date_after",
                                    }
                                ]
                            }
                        ],
                    )
                ),
                [],
            ),
            (
                "too_slow_to_inline_with_a_field_filter_on_an_events_column_in_an_action_step",
                lambda t: t._slow_cohort_on_action(
                    [{"type": "data_warehouse", "key": "distinct_id", "operator": "is_set"}]
                ),
                [],
            ),
            (
                "too_slow_to_inline_with_an_event_property_filter_in_an_action_step",
                lambda t: t._slow_cohort_on_action([{"type": "event", "key": "$browser", "value": "Chrome"}]),
                [],
            ),
            (
                "too_slow_to_inline_with_hidden_cohort_in_an_action_step_by_a_boolean_id",
                lambda t: t._slow_cohort_on_action_with_boolean_cohort_id(),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_a_hidden_cohort_in_a_nested_behavioral_action",
                lambda t: t._slow_cohort_with_event_filters(
                    [
                        t._behavioral_leaf(
                            key=t._action([{"type": "cohort", "key": "id", "value": t.hidden.pk}]).id,
                            event_type="actions",
                        )
                    ]
                ),
                ["cohort"],
            ),
            (
                "missing_cohort",
                lambda t: _hogql("SELECT id FROM persons WHERE id IN COHORT 99999999"),
                [],
            ),
            (
                "too_slow_to_inline_with_readable_read_in_an_event_filter",
                lambda t: t._slow_cohort_with_event_filter(f"person_id IN COHORT {t.visible.pk}"),
                [],
            ),
            (
                "too_slow_to_inline_with_hidden_exclusion_in_an_event_filter",
                lambda t: t._slow_cohort_with_event_filter(f"person_id NOT IN COHORT {t.hidden.pk}"),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_a_subquery_in_an_event_filter",
                lambda t: t._slow_cohort_with_event_filter("person_id IN (SELECT person_id FROM cohort_people)"),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_an_unparseable_event_filter",
                lambda t: t._slow_cohort_with_event_filter("person_id IN ("),
                [],
            ),
            (
                "too_slow_to_inline_with_an_event_filter_that_reads_no_cohort",
                lambda t: t._slow_cohort_with_event_filter("properties.$browser = 'Chrome'"),
                [],
            ),
            (
                "too_slow_to_inline_with_hidden_read_in_a_top_level_hogql_filter",
                lambda t: t._slow_cohort_query(t._slow_cohort_with_hogql_filter(f"person_id IN COHORT {t.hidden.pk}")),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_read_in_a_nested_cohorts_hogql_filter",
                lambda t: t._slow_outer_cohort_query(
                    t._slow_cohort_with_hogql_filter(f"person_id IN COHORT {t.hidden.pk}")
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_cohort_in_an_action_step",
                lambda t: t._slow_cohort_on_action([{"type": "cohort", "key": "id", "value": t.hidden.pk}]),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_cohort_in_a_sequence_action_step",
                lambda t: t._slow_cohort_on_action(
                    [{"type": "cohort", "key": "id", "value": t.hidden.pk}], as_sequence_step=True
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_read_in_an_action_step_hogql_filter",
                lambda t: t._slow_cohort_on_action([{"type": "hogql", "key": f"person_id IN COHORT {t.hidden.pk}"}]),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_cohort_in_an_action_step_by_a_signed_id",
                lambda t: t._slow_cohort_on_action([{"type": "cohort", "key": "id", "value": f"+{t.hidden.pk}"}]),
                ["cohort"],
            ),
            *[
                (
                    f"too_slow_to_inline_with_an_action_step_{reference_type}_filter_on_a_dynamic_cohort_over_hidden",
                    lambda t, reference_type=reference_type: t._slow_cohort_on_action(
                        [{"type": reference_type, "key": "id", "value": t._outer_cohort(t.hidden).pk}]
                    ),
                    ["cohort"],
                )
                for reference_type in ("static-cohort", "precalculated-cohort")
            ],
            (
                "too_slow_to_inline_on_an_action_named_by_a_signed_id",
                lambda t: t._slow_cohort_on_action(
                    [{"type": "cohort", "key": "id", "value": t.hidden.pk}],
                    action_key=lambda action_id: f"+{action_id}",
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_an_action_call_in_an_event_filter_fails_closed",
                lambda t: t._slow_cohort_with_event_filter(
                    f"matchesAction({t._action([{'type': 'cohort', 'key': 'id', 'value': t.hidden.pk}]).id})"
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_a_readable_cohort_in_an_action_step",
                lambda t: t._slow_cohort_on_action([{"type": "cohort", "key": "id", "value": t.visible.pk}]),
                [],
            ),
            (
                "too_slow_to_inline_with_hidden_static_nested",
                lambda t: t._slow_outer_cohort_query(t.hidden),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_a_test_account_filter_over_hidden",
                lambda t: t._slow_cohort_query(t._cohort_filtering_test_accounts_by_hidden()),
                ["cohort"],
            ),
            (
                "inlined_with_readable_static_nested",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t.visible).pk}",
                    inlineCohortCalculation="always",
                ),
                [],
            ),
        ]
    )
    def test_cohort_reads_are_denied_when_they_reach_a_hidden_cohort(self, _name, build_query, expected):
        query = build_query(self)

        assert denied_query_resources(self.user, self.team, [query]) == expected

    @parameterized.expand(
        [
            ("cohort", "products.cohorts.backend.facade.api.get_cohort_query_ref"),
            ("readable_cohorts", "posthog.hogql.cohort_access._list_readable_cohorts"),
            ("inline_definition", "posthog.hogql_queries.hogql_cohort_query.HogQLCohortQuery.get_query"),
        ]
    )
    def test_a_failed_cohort_lookup_is_denied(self, _name, lookup):
        query = _hogql(
            f"SELECT id FROM persons WHERE id IN COHORT {self.visible_dynamic.pk}", inlineCohortCalculation="always"
        )

        with patch(lookup, side_effect=RuntimeError("lookup failed")):
            assert denied_query_resources(self.user, self.team, [query]) == ["cohort"]

    @parameterized.expand([("hidden_static", "hidden", True), ("hidden_dynamic", "hidden_dynamic", False)])
    def test_a_definition_inlines_unless_it_expands_a_hidden_cohort(self, _name, nested, inlines):
        modifiers = create_default_modifiers_for_team(self.team)
        modifiers.inlineCohortCalculation = InlineCohortCalculation.ALWAYS
        context = HogQLContext(
            team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True, modifiers=modifiers
        )

        inlined = inline_cohort_query(self._outer_cohort(getattr(self, nested)).pk, False, None, context)

        assert (inlined is not None) == inlines

    @patch("posthog.hogql.functions.cohort._is_inline_flag_enabled", return_value=False)
    def test_a_hidden_inline_read_is_denied_while_the_inline_flag_is_off(self, _flag):
        query = _hogql(f"SELECT id FROM persons WHERE id IN COHORT {self._outer_cohort(self.hidden_dynamic).pk}")

        assert denied_query_resources(self.user, self.team, [query]) == ["cohort"]

    @patch("posthog.hogql.functions.cohort._is_inline_flag_enabled", return_value=False)
    def test_an_action_filter_with_a_malformed_type_does_not_fail_a_stored_membership_read(self, _flag):
        query = self._slow_cohort_on_action([{"type": ["event"], "key": "$browser", "value": 1}])
        context = HogQLContext(team_id=self.team.pk, team=self.team, user=self.user, enable_select_queries=True)

        prepare_ast_for_printing(parse_select(query["query"]), context=context, dialect="clickhouse")

        assert not context.cohort_lookup_failed

    def test_a_failed_lookup_while_checking_a_direct_membership_read_counts_as_hidden(self):
        context = HogQLContext(
            team_id=self.team.pk, team=self.team, user=self.user, reads_cohort_membership_directly=True
        )

        with patch("posthog.hogql.cohort_access._list_readable_cohorts", side_effect=RuntimeError("lookup failed")):
            assert reads_hidden_cohort(context)
