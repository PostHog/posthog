import json
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, User

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.facade.testing import create_access_control, create_property_access_control
from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.facade.api import create_cohort_from_filters
from products.cohorts.backend.models.cohort import Cohort, CohortPopulationMode
from products.event_definitions.backend.models import PropertyDefinition

SALARY = {"key": "salary", "type": "person", "value": "100000", "operator": "gt"}
PLAN = {"key": "plan", "type": "person", "value": "pro", "operator": "exact"}


def _behavioral(event_filters: list[dict]) -> dict:
    return {
        "key": "$pageview",
        "type": "behavioral",
        "value": "performed_event",
        "event_type": "events",
        "time_value": 30,
        "time_interval": "day",
        "event_filters": event_filters,
    }


def _filters(*criteria: dict) -> dict:
    return {"properties": {"type": "AND", "values": [{"type": "AND", "values": list(criteria)}]}}


def _on_action(action_id: int) -> dict:
    return {
        "key": action_id,
        "type": "behavioral",
        "value": "performed_event",
        "event_type": "actions",
        "time_value": 30,
        "time_interval": "day",
    }


def _includes(cohort: Cohort) -> dict:
    return {"key": "id", "type": "cohort", "value": cohort.pk}


class TestCohortPropertyAccessControl(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

    def _restrict(
        self, name: str, property_type: int, group_type_index: int | None = None, *, member_can_read: bool = False
    ) -> None:
        definition = PropertyDefinition.objects.create(
            team=self.team, name=name, property_type="String", type=property_type, group_type_index=group_type_index
        )
        create_property_access_control(
            team_id=self.team.pk, property_definition_id=definition.id, access_level=PropertyAccessLevel.NONE.value
        )
        if member_can_read:
            create_property_access_control(
                team_id=self.team.pk,
                property_definition_id=definition.id,
                access_level=PropertyAccessLevel.READ.value,
                organization_member_id=self.organization_membership.id,
            )

    def _create(self, filters: dict, **extra: Any):
        return self.client.post(
            f"/api/projects/{self.team.id}/cohorts/", {"name": "new cohort", "filters": filters, **extra}, format="json"
        )

    def _patch(self, cohort: Cohort, data: dict):
        return self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort.pk}/", data, format="json")

    def _assert_refused(self, response, *in_detail: str) -> None:
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["code"], "restricted_property")
        for text in in_detail:
            self.assertIn(text, response.json()["detail"])

    @parameterized.expand(
        [
            ("person_property", ("salary", PropertyDefinition.Type.PERSON), SALARY, {}, 400),
            ("readable_person_property", ("salary", PropertyDefinition.Type.PERSON), SALARY, {"readable": True}, 201),
            (
                "parent_of_restricted_path",
                ("profile.tax_id", PropertyDefinition.Type.PERSON),
                {"key": "profile", "type": "person", "value": "x", "operator": "icontains"},
                {},
                400,
            ),
            (
                "event_property_in_behavioral_filter",
                ("$ip", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "$ip", "type": "event", "value": "10.0.0.1", "operator": "exact"}]),
                {},
                400,
            ),
            (
                "person_property_set_by_an_event",
                ("salary", PropertyDefinition.Type.PERSON),
                _behavioral([{"key": "$set.salary", "type": "event", "value": "100000", "operator": "gt"}]),
                {},
                400,
            ),
            (
                "dotted_event_property_in_native_json_spelling",
                ("profile.tax_id", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "profile%2Etax_id", "type": "event", "value": "x", "operator": "icontains"}]),
                {},
                400,
            ),
            (
                "dotted_event_property_restricted_in_native_json_spelling",
                ("profile%2Etax_id", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "profile.tax_id", "type": "event", "value": "x", "operator": "icontains"}]),
                {},
                400,
            ),
            (
                "unparseable_properties_text",
                ("salary", PropertyDefinition.Type.PERSON),
                _behavioral(
                    [{"key": "$unparseable_properties", "type": "event", "value": "salary", "operator": "icontains"}]
                ),
                {},
                400,
            ),
            (
                "empty_person_property_key",
                ("salary", PropertyDefinition.Type.PERSON),
                {"key": "", "type": "person", "value": "100000", "operator": "icontains"},
                {},
                400,
            ),
            (
                "virtual_person_property",
                ("$initial_referring_domain", PropertyDefinition.Type.PERSON),
                {
                    "key": "$virt_initial_referring_domain_type",
                    "type": "person",
                    "value": "$direct",
                    "operator": "exact",
                },
                {},
                400,
            ),
            (
                "literal_percent_encoded_person_property",
                ("salary%2Eusd", PropertyDefinition.Type.PERSON),
                {"key": "salary%2Eusd", "type": "person", "value": "100000", "operator": "exact"},
                {},
                400,
            ),
            (
                "literal_percent_encoded_key_of_a_readable_person_property",
                ("profile.tax_id", PropertyDefinition.Type.PERSON),
                {"key": "profile%2Etax_id", "type": "person", "value": "x", "operator": "exact"},
                {},
                201,
            ),
            (
                "group_property_set_by_an_event",
                ("industry", PropertyDefinition.Type.GROUP, 0),
                _behavioral([{"key": "$group_set.industry", "type": "event", "value": "retail", "operator": "exact"}]),
                {},
                400,
            ),
            (
                "hogql_event_filter",
                ("salary", PropertyDefinition.Type.PERSON),
                _behavioral([{"key": "person.properties.salary > 100000", "type": "hogql"}]),
                {},
                400,
            ),
            (
                "unparseable_properties_text_with_a_group_restriction",
                ("industry", PropertyDefinition.Type.GROUP, 0),
                _behavioral(
                    [{"key": "$unparseable_properties", "type": "event", "value": "retail", "operator": "icontains"}]
                ),
                {},
                400,
            ),
            (
                "feature_flags_map",
                ("$feature/secret-flag", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "$feature_flags", "type": "event", "value": "secret", "operator": "icontains"}]),
                {},
                400,
            ),
            (
                "feature_flags_map_entry",
                ("$feature/secret-flag", PropertyDefinition.Type.EVENT),
                _behavioral(
                    [{"key": "$feature_flags.secret-flag", "type": "event", "value": "test", "operator": "exact"}]
                ),
                {},
                400,
            ),
            (
                "active_feature_flags",
                ("$feature/secret-flag", PropertyDefinition.Type.EVENT),
                _behavioral(
                    [{"key": "$active_feature_flags", "type": "event", "value": "secret", "operator": "icontains"}]
                ),
                {},
                400,
            ),
            (
                "flag_property_with_the_whole_flag_map_restricted",
                ("$feature_flags", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "$feature/checkout", "type": "event", "value": "test", "operator": "exact"}]),
                {},
                400,
            ),
            (
                "active_flags_with_the_whole_flag_map_restricted",
                ("$feature_flags", PropertyDefinition.Type.EVENT),
                _behavioral(
                    [{"key": "$active_feature_flags", "type": "event", "value": "checkout", "operator": "icontains"}]
                ),
                {},
                400,
            ),
            (
                "element_text_with_the_elements_chain_restricted",
                ("$elements_chain", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "text", "type": "element", "value": "Buy", "operator": "exact"}]),
                {},
                400,
            ),
            (
                "literal_percent_encoded_event_property",
                ("salary%2Eusd", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "salary%2Eusd", "type": "event", "value": "1", "operator": "exact"}]),
                {},
                400,
            ),
            (
                "element_text_with_el_text_restricted",
                ("$el_text", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "text", "type": "element", "value": "Buy", "operator": "exact"}]),
                {},
                400,
            ),
            (
                "readable_event_property_in_behavioral_filter",
                ("$ip", PropertyDefinition.Type.EVENT),
                _behavioral([{"key": "$browser", "type": "event", "value": "Chrome", "operator": "exact"}]),
                {},
                201,
            ),
            ("static_cohort", ("salary", PropertyDefinition.Type.PERSON), SALARY, {"is_static": True}, 400),
        ]
    )
    def test_create_with_criteria_the_member_cannot_read(self, _name, restriction, criterion, options, expected):
        self._restrict(*restriction, member_can_read=options.get("readable", False))

        response = self._create(_filters(criterion), is_static=options.get("is_static", False))

        if expected == 400:
            self._assert_refused(response)
            self.assertFalse(Cohort.objects.filter(team=self.team, name="new cohort").exists())
        else:
            self.assertEqual(response.status_code, expected, response.json())

    def test_workflow_import_creating_a_cohort_on_a_property_the_member_cannot_read(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)

        with self.assertRaisesRegex(ValueError, "salary"):
            create_cohort_from_filters(
                team_id=self.team.pk,
                user_id=self.user.pk,
                was_impersonated=False,
                name="earners",
                description="",
                filters=_filters(SALARY),
            )

        self.assertFalse(Cohort.objects.filter(team=self.team, name="earners").exists())

    def test_create_a_static_cohort_from_a_query(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "probe",
                "is_static": True,
                "query": {"kind": "HogQLQuery", "query": "select id from persons where properties.plan = 'pro'"},
            },
            format="json",
        )

        self._assert_refused(response, "query")
        self.assertFalse(Cohort.objects.filter(team=self.team, name="probe").exists())

    def test_create_with_a_criterion_the_check_cannot_parse(self):
        self._restrict("$ip", PropertyDefinition.Type.EVENT)
        criterion = {
            **_behavioral([{"key": "$ip", "type": "event", "value": "10.0.0.1", "operator": "exact"}]),
            "value": "performed_event_multiple",
            "operator": "gt",
        }

        response = self._create(_filters(criterion))

        self._assert_refused(response)

    def test_include_a_cohort_whose_stored_criterion_the_check_cannot_parse(self):
        self._restrict("$ip", PropertyDefinition.Type.EVENT)
        stored = {
            **_behavioral([{"key": "$ip", "type": "event", "value": "10.0.0.1", "operator": "exact"}]),
            "value": "performed_event_multiple",
            "operator": "gt",
        }
        included = Cohort.objects.create(team=self.team, name="visitors", filters=_filters(stored))

        response = self._create(_filters(_includes(included)))

        self._assert_refused(response, "'visitors'")

    def test_include_a_cohort_whose_stored_event_filter_the_check_cannot_parse(self):
        self._restrict("$ip", PropertyDefinition.Type.EVENT)
        stored = _behavioral([{"key": "$ip", "type": "event", "operator": "exact"}])
        included = Cohort.objects.create(team=self.team, name="visitors", filters=_filters(stored))

        response = self._create(_filters(_includes(included)))

        self._assert_refused(response, "'visitors'")

    def test_include_an_action_whose_step_filter_the_check_cannot_parse(self):
        self._restrict("$ip", PropertyDefinition.Type.EVENT)
        action = create_action(
            team_id=self.team.pk,
            name="ip visits",
            steps_json=[{"event": "$pageview", "properties": [{"key": "$ip", "type": "event", "operator": "exact"}]}],
        )

        response = self._create(_filters(_on_action(action.id)))

        self._assert_refused(response, "'ip visits'", "can't be checked")

    @parameterized.expand(
        [
            ("stored_sql_expression", lambda _team: _behavioral([{"key": "1 = 1", "type": "hogql"}])),
            (
                "stored_reference_to_a_cohort_with_hidden_criteria",
                lambda team: _includes(Cohort.objects.create(team=team, name="earners", filters=_filters(SALARY))),
            ),
        ]
    )
    def test_member_edits_another_criterion_next_to_a_stored_one_they_cannot_check(self, _name, make_criterion):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        stored = make_criterion(self.team)
        cohort = Cohort.objects.create(team=self.team, name="probe", filters=_filters(stored, PLAN))

        response = self._patch(cohort, {"filters": _filters(stored, {**PLAN, "value": "free"})})

        self._assert_refused(response, "Ask someone with access to change")
        self.assertNotIn("add it", response.json()["detail"])

    @parameterized.expand(
        [("delete_resending_the_query", {"deleted": True}), ("rename_resending_the_query", {"name": "renamed"})]
    )
    def test_member_saves_a_query_cohort_without_changing_its_query(self, _name, extra):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        query = {"kind": "HogQLQuery", "query": "select id from persons where properties.plan = 'pro'"}
        cohort = Cohort.objects.create(team=self.team, name="probe", is_static=True, query=query)

        response = self._patch(cohort, {"query": query, **extra})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

    @parameterized.expand(
        [
            ("delete_sending_a_new_query", False, {"deleted": True, "query": "new"}),
            ("restore", True, {"deleted": False}),
            ("restore_resending_the_query", True, {"deleted": False, "query": "stored"}),
        ]
    )
    def test_member_cannot_run_a_query_cohort_through_delete_or_restore(self, _name, stored_deleted, data):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        stored = {"kind": "HogQLQuery", "query": "select id from persons where properties.plan = 'pro'"}
        new = {"kind": "HogQLQuery", "query": "select id from persons where properties.salary = '100000'"}
        cohort = Cohort.objects.create(
            team=self.team, name="probe", is_static=True, query=stored, deleted=stored_deleted
        )
        body = {**data, **({"query": {"new": new, "stored": stored}[data["query"]]} if "query" in data else {})}

        response = self._patch(cohort, body)

        self._assert_refused(response, "query")
        cohort.refresh_from_db()
        self.assertEqual((cohort.deleted, cohort.query), (stored_deleted, stored))

    def test_file_system_undo_delete_refuses_a_query_cohort(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        query = {"kind": "HogQLQuery", "query": "select id from persons where properties.plan = 'pro'"}
        cohort = Cohort.objects.create(team=self.team, name="probe", is_static=True, query=query, deleted=True)

        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "cohort", "ref": str(cohort.pk)}]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("built from a query", str(response.json()))
        cohort.refresh_from_db()
        self.assertTrue(cohort.deleted)

    def test_multipart_put_that_leaves_out_is_static_cannot_add_hidden_criteria(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        cohort = Cohort.objects.create(team=self.team, name="earners", is_static=True)

        response = self.client.put(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}/",
            {"name": "earners", "filters": json.dumps(_filters(SALARY))},
            format="multipart",
        )

        self._assert_refused(response, "salary")
        cohort.refresh_from_db()
        self.assertTrue(cohort.is_static)

    @patch("posthog.tasks.calculate_cohort.insert_cohort_from_query.delay")
    def test_rename_resending_the_stored_query_does_not_rerun_it_for_a_restricted_member(self, insert_from_query):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        query = {"kind": "HogQLQuery", "query": "select id from persons where properties.plan = 'pro'"}
        cohort = Cohort.objects.create(team=self.team, name="probe", is_static=True, query=query)

        response = self._patch(cohort, {"name": "renamed", "query": query})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        insert_from_query.assert_not_called()
        cohort.refresh_from_db()
        self.assertEqual((cohort.name, cohort.query), ("renamed", query))

    @parameterized.expand([("replace",), ("append",)])
    @patch("posthog.api.cohort.is_static_cohort_replace_enabled", return_value=True)
    @patch("posthog.tasks.calculate_cohort.insert_cohort_from_query.delay")
    def test_population_mode_resending_stored_query_is_refused_for_a_restricted_member(
        self, population_mode, insert_from_query, _mock_flag
    ):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        query = {"kind": "HogQLQuery", "query": "select id from persons where properties.plan = 'pro'"}
        cohort = Cohort.objects.create(team=self.team, name="probe", is_static=True, query=query)

        response = self._patch(cohort, {"query": query, "population_mode": population_mode})

        self._assert_refused(response, "built from a query")
        insert_from_query.assert_not_called()
        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        self.assertIsNone(cohort.pending_population_mode)

    @patch("posthog.api.cohort.is_static_cohort_replace_enabled", return_value=True)
    @patch("posthog.tasks.calculate_cohort.insert_cohort_from_query.delay")
    def test_population_mode_replace_resending_stored_query_queues_for_unrestricted_member(
        self, insert_from_query, _mock_flag
    ):
        query = {"kind": "HogQLQuery", "query": "select id from persons where properties.plan = 'pro'"}
        cohort = Cohort.objects.create(team=self.team, name="probe", is_static=True, query=query)

        response = self._patch(cohort, {"query": query, "population_mode": "replace"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        insert_from_query.assert_called_once_with(cohort.pk, self.team.id)
        cohort.refresh_from_db()
        self.assertTrue(cohort.is_calculating)
        self.assertEqual(cohort.pending_population_mode, CohortPopulationMode.REPLACE)

    def test_create_a_static_cohort_with_empty_filters(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)

        response = self._create({"properties": {}}, is_static=True)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())

    def test_update_adding_a_property_the_member_cannot_read(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        cohort = Cohort.objects.create(team=self.team, name="plan", filters=_filters(PLAN))

        response = self._patch(cohort, {"filters": _filters(PLAN, SALARY)})

        self._assert_refused(response, "salary", "Remove them")
        cohort.refresh_from_db()
        self.assertEqual(cohort.filters, _filters(PLAN))

    @parameterized.expand(
        [
            ("delete_sending_new_criteria", False, 400),
            ("delete_resending_stored_criteria", True, 200),
        ]
    )
    def test_member_deletes_a_cohort(self, _name, stored_uses_salary, expected):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        stored = _filters(SALARY, PLAN) if stored_uses_salary else _filters(PLAN)
        cohort = Cohort.objects.create(team=self.team, name="cohort", filters=stored)
        body = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.pk}/").json()
        if not stored_uses_salary:
            body["filters"] = _filters(PLAN, SALARY)

        response = self._patch(cohort, {**body, "deleted": True})

        if expected == 400:
            self._assert_refused(response, "salary")
            cohort.refresh_from_db()
            self.assertEqual((cohort.deleted, cohort.filters), (False, stored))
        else:
            self.assertEqual(response.status_code, expected, response.json())

    @parameterized.expand(
        [
            ("rename_resending_criteria", False, {"name": "renamed", "filters": _filters(SALARY, PLAN)}, 200),
            ("remove_restricted_property", False, {"filters": _filters(PLAN)}, 200),
            ("edit_next_to_restricted_property", False, {"filters": _filters(SALARY, {**PLAN, "value": "free"})}, 400),
            ("flip_static_to_dynamic", True, {"is_static": False}, 400),
            (
                "wrap_restricted_value_in_a_group",
                False,
                {"filters": _filters({**SALARY, "value": {"type": "AND", "values": ["100000"]}}, PLAN)},
                400,
            ),
        ]
    )
    def test_member_edits_a_cohort_that_already_uses_a_restricted_property(
        self, _name, stored_is_static, data, expected
    ):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        cohort = Cohort.objects.create(
            team=self.team, name="earners", filters=_filters(SALARY, PLAN), is_static=stored_is_static
        )

        response = self._patch(cohort, data)

        if expected == 400:
            self._assert_refused(response, "salary", "Ask someone with access")
        else:
            self.assertEqual(response.status_code, expected, response.json())

    @parameterized.expand(
        [
            ("dynamic", False, 400),
            ("static", True, 201),
        ]
    )
    def test_include_a_cohort_whose_nested_criteria_use_a_restricted_property(self, _name, inner_static, expected):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        inner = Cohort.objects.create(team=self.team, name="earners", filters=_filters(SALARY), is_static=inner_static)
        middle = Cohort.objects.create(team=self.team, name="middle", filters=_filters(_includes(inner)))

        response = self._create(_filters(PLAN, _includes(middle)))

        if expected == 400:
            self._assert_refused(response, "'earners'", "salary")
        else:
            self.assertEqual(response.status_code, expected, response.json())

    def test_include_a_cohort_whose_stored_event_filters_include_an_unreadable_cohort(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        earners = Cohort.objects.create(team=self.team, name="earners", filters=_filters(SALARY))
        visitors = Cohort.objects.create(
            team=self.team, name="visitors", filters=_filters(_behavioral([_includes(earners)]))
        )

        response = self._create(_filters(_includes(visitors)))

        self._assert_refused(response, "'earners'", "salary")

    def test_include_a_cohort_whose_stored_event_filters_match_an_unreadable_action(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        action = create_action(
            team_id=self.team.pk, name="earner visits", steps_json=[{"event": "$pageview", "properties": [SALARY]}]
        )
        visitors = Cohort.objects.create(
            team=self.team, name="visitors", filters=_filters(_behavioral([_on_action(action.id)]))
        )

        response = self._create(_filters(_includes(visitors)))

        self._assert_refused(response, "'earner visits'", "salary")

    def test_refusal_hides_the_name_and_properties_of_an_action_the_member_cannot_view(self):
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        other = User.objects.create_and_join(self.organization, "other@example.com", "")
        action = create_action(
            team_id=self.team.pk,
            name="private visits",
            steps_json=[{"event": "$pageview", "properties": [SALARY]}],
            created_by=other,
        )
        create_access_control(team_id=self.team.pk, resource="action", resource_id=str(action.id), access_level="none")

        response = self._create(_filters(_on_action(action.id)))

        self._assert_refused(response, f"Action with ID {action.id}")
        self.assertNotIn("private visits", response.json()["detail"])
        self.assertNotIn("salary", response.json()["detail"])

    @parameterized.expand(
        [("without_action_read", ["cohort:write"], False), ("with_action_read", ["cohort:write", "action:read"], True)]
    )
    def test_refusal_names_an_action_only_to_a_token_that_can_read_actions(self, _name, scopes, names_shown):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        action = create_action(
            team_id=self.team.pk, name="earner visits", steps_json=[{"event": "$pageview", "properties": [SALARY]}]
        )
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "new cohort", "filters": _filters(_on_action(action.id))},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        self._assert_refused(response, f"ID {action.id}")
        self.assertEqual("earner visits" in response.json()["detail"], names_shown)

    @parameterized.expand(
        [
            ("restricted_criterion", "salary", PropertyDefinition.Type.PERSON, "salary", {"filters": _filters(SALARY)}),
            (
                "legacy_groups_with_a_restricted_criterion",
                "salary",
                PropertyDefinition.Type.PERSON,
                "salary",
                {"groups": [{"properties": [SALARY]}]},
            ),
            ("readable_criterion", "salary", PropertyDefinition.Type.PERSON, None, {"filters": _filters(PLAN)}),
            (
                "static_cohort",
                "salary",
                PropertyDefinition.Type.PERSON,
                None,
                {"filters": _filters(SALARY), "is_static": True},
            ),
            (
                "static_cohort_still_being_populated",
                "salary",
                PropertyDefinition.Type.PERSON,
                "salary",
                {"filters": _filters(SALARY), "is_static": True, "is_calculating": True},
            ),
            (
                "unparseable_criterion_next_to_a_parseable_one",
                "$ip",
                PropertyDefinition.Type.EVENT,
                "can't be checked",
                {
                    "filters": _filters(
                        {
                            **_behavioral([{"key": "$ip", "type": "event", "value": "10.0.0.1", "operator": "exact"}]),
                            "value": "performed_event_multiple",
                            "operator": "gt",
                        },
                        PLAN,
                    )
                },
            ),
        ]
    )
    def test_file_system_undo_delete_checks_the_cohort_criteria(
        self, _name, restricted_name, restricted_type, expected_detail, stored
    ):
        self._restrict(restricted_name, restricted_type)
        cohort = Cohort.objects.create(team=self.team, name="earners", deleted=True, **stored)

        response = self.client.post(
            f"/api/projects/{self.team.id}/file_system/undo_delete/",
            {"items": [{"type": "cohort", "ref": str(cohort.pk)}]},
            format="json",
        )

        cohort.refresh_from_db()
        if expected_detail is None:
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            self.assertFalse(cohort.deleted)
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
            self.assertIn(expected_detail, str(response.json()))
            self.assertTrue(cohort.deleted)

    @parameterized.expand(
        [
            ("restore_with_restricted_criteria", _filters(SALARY, PLAN), {}, {}, 400),
            (
                "restore_resending_restricted_criteria",
                _filters(SALARY, PLAN),
                {},
                {"filters": _filters(SALARY, PLAN)},
                400,
            ),
            ("restore_with_readable_criteria", _filters(PLAN), {}, {}, 200),
            ("restore_a_static_cohort_with_restricted_criteria", _filters(SALARY, PLAN), {"is_static": True}, {}, 200),
            (
                "restore_a_static_cohort_still_being_populated",
                _filters(SALARY, PLAN),
                {"is_static": True, "is_calculating": True},
                {},
                400,
            ),
            (
                "restore_a_static_cohort_as_dynamic",
                _filters(SALARY, PLAN),
                {"is_static": True},
                {"is_static": False},
                400,
            ),
        ]
    )
    def test_member_restores_a_deleted_cohort(self, _name, stored, stored_state, extra, expected):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        cohort = Cohort.objects.create(team=self.team, name="cohort", filters=stored, deleted=True, **stored_state)

        response = self._patch(cohort, {"deleted": False, **extra})

        cohort.refresh_from_db()
        if expected == 400:
            self._assert_refused(response, "salary")
            self.assertTrue(cohort.deleted)
        else:
            self.assertEqual(response.status_code, expected, response.json())
            self.assertFalse(cohort.deleted)

    @parameterized.expand(
        [
            ("restricted_property", SALARY),
            ("sql_expression", _behavioral([{"key": "1 = 1", "type": "hogql"}])),
        ]
    )
    def test_member_edits_a_cohort_whose_stored_criteria_do_not_parse(self, _name, criterion):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        cohort = Cohort.objects.create(
            team=self.team,
            name="legacy",
            filters={"properties": {"type": "AND", "values": [{"type": "AND", "values": [None]}]}},
        )

        response = self._patch(cohort, {"filters": _filters(criterion)})

        self._assert_refused(response)

    @parameterized.expand(
        [
            ("editor_adds_the_equivalent_explicit_datetime", {}, {"explicit_datetime": "-30d"}, 200),
            ("explicit_datetime_changes_the_range", {}, {"explicit_datetime": "-7d"}, 400),
            (
                "aliased_multiple_event_gets_the_equivalent_explicit_datetime",
                {"value": "performed_event_multiple_times", "operator": "gte", "operator_value": 2},
                {"explicit_datetime": "-30d"},
                200,
            ),
            (
                "stopped_event_drops_an_explicit_datetime_it_reads_differently",
                {
                    "value": "stopped_performing_event",
                    "seq_time_value": 7,
                    "seq_time_interval": "day",
                    "explicit_datetime": "-30d",
                },
                {"explicit_datetime": None},
                400,
            ),
            (
                "minute_window_reads_explicit_datetime_differently_in_realtime",
                {"time_value": 30, "time_interval": "minute"},
                {"explicit_datetime": "-30m"},
                400,
            ),
        ]
    )
    def test_member_renames_a_behavioral_cohort_resent_by_the_editor(self, _name, stored_extra, sent_extra, expected):
        self._restrict("$ip", PropertyDefinition.Type.EVENT)
        stored = {
            **_behavioral([{"key": "$ip", "type": "event", "value": "10.0.0.1", "operator": "exact"}]),
            **stored_extra,
        }
        sent = {key: value for key, value in {**stored, **sent_extra}.items() if value is not None}
        cohort = Cohort.objects.create(team=self.team, name="visitors", filters=_filters(stored))

        response = self._patch(cohort, {"name": "renamed", "filters": _filters(sent)})

        if expected == 400:
            self._assert_refused(response, "$ip")
        else:
            self.assertEqual(response.status_code, expected, response.json())

    @parameterized.expand(
        [
            ("same_cohort", 0, 200),
            ("other_cohort", 1000, 400),
        ]
    )
    def test_member_renames_a_cohort_stored_with_a_string_cohort_id(self, _name, sent_id_offset, expected):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        included = Cohort.objects.create(team=self.team, name="plan", filters=_filters(PLAN))
        Cohort.objects.create(team=self.team, name="other", filters=_filters(PLAN), pk=included.pk + 1000)
        cohort = Cohort.objects.create(
            team=self.team,
            name="earners",
            filters=_filters(SALARY, {"key": "id", "type": "cohort", "value": str(included.pk)}),
        )

        response = self._patch(
            cohort,
            {
                "name": "renamed",
                "filters": _filters(SALARY, {"key": "id", "type": "cohort", "value": included.pk + sent_id_offset}),
            },
        )

        if expected == 400:
            self._assert_refused(response, "salary")
        else:
            self.assertEqual(response.status_code, expected, response.json())

    def test_include_a_cohort_with_a_legacy_group_property_criterion(self):
        self._restrict("industry", PropertyDefinition.Type.GROUP, 0)
        legacy = Cohort.objects.create(
            team=self.team,
            name="retail",
            groups=[{"properties": [{"key": "industry", "type": "group", "value": "retail", "group_type_index": 0}]}],
        )

        response = self._create(_filters(_includes(legacy)))

        self._assert_refused(response, "'retail'", "industry")

    @parameterized.expand(
        [
            ("person_property", {"event": "$pageview", "properties": [SALARY]}, "salary", "main_step"),
            (
                "hogql_property",
                {"event": "$pageview", "properties": [{"key": "1 = 1", "type": "hogql"}]},
                "SQL expression",
                "main_step",
            ),
            ("url", {"event": "$pageview", "url": "/billing"}, "$current_url", "main_step"),
            (
                "session_property",
                {"event": "$pageview", "properties": [{"key": "$entry_current_url", "type": "session", "value": "x"}]},
                "SQL expression",
                "main_step",
            ),
            (
                "person_property_in_included_cohort",
                {"event": "$pageview", "properties": [SALARY]},
                "salary",
                "included_cohort",
            ),
            ("person_property_in_sequence_step", {"event": "$pageview", "properties": [SALARY]}, "salary", "sequence"),
            ("element_text", {"event": "$autocapture", "text": "Buy"}, "text", "main_step"),
            ("element_text_on_a_step_for_another_event", {"event": "$pageview", "text": "Buy"}, None, "main_step"),
            ("readable_steps", {"event": "$pageview", "properties": [PLAN]}, None, "main_step"),
        ]
    )
    def test_behavioral_criterion_on_an_action_with_unreadable_steps(self, _name, step, in_detail, placement):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        self._restrict("$current_url", PropertyDefinition.Type.EVENT)
        self._restrict("$elements_chain", PropertyDefinition.Type.EVENT)
        action = create_action(team_id=self.team.pk, name="earner visits", steps_json=[step])
        on_action = _on_action(action.id)
        criterion = on_action
        if placement == "included_cohort":
            criterion = _includes(Cohort.objects.create(team=self.team, name="visitors", filters=_filters(on_action)))
        elif placement == "sequence":
            criterion = {
                **_behavioral([]),
                "value": "performed_event_sequence",
                "seq_event": action.id,
                "seq_event_type": "actions",
                "seq_time_value": 1,
                "seq_time_interval": "day",
            }

        response = self._create(_filters(criterion))

        if in_detail is None:
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        else:
            self._assert_refused(response, "'earner visits'", in_detail)

    def test_behavioral_criterion_on_an_action_whose_step_filters_on_an_unreadable_cohort(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        earners = Cohort.objects.create(team=self.team, name="earners", filters=_filters(SALARY))
        action = create_action(
            team_id=self.team.pk,
            name="earner visits",
            steps_json=[{"event": "$pageview", "properties": [_includes(earners)]}],
        )
        on_action = _on_action(action.id)

        response = self._create(_filters(on_action))

        self._assert_refused(response, "'earners'", "salary")

    def test_delete_sending_criteria_that_include_a_deleted_cohort(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        hidden = Cohort.objects.create(team=self.team, name="earners", filters=_filters(SALARY), deleted=True)
        cohort = Cohort.objects.create(team=self.team, name="cohort", filters=_filters(PLAN))
        body = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.pk}/").json()
        body["filters"] = _filters(PLAN, _includes(hidden))

        response = self._patch(cohort, {**body, "deleted": True})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        cohort.refresh_from_db()
        self.assertEqual((cohort.deleted, cohort.filters), (False, _filters(PLAN)))

    def test_create_with_a_legacy_groups_payload_the_member_cannot_read(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "new cohort", "groups": [{"properties": [SALARY]}]},
            format="json",
        )

        self._assert_refused(response, "salary")

    def test_create_with_legacy_groups_where_one_group_fails_conversion(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "new cohort",
                "is_static": True,
                "groups": [{"properties": [SALARY]}, {"properties": [{"key": "x", "type": "person"}]}],
            },
            format="json",
        )

        self._assert_refused(response, "salary")

    def test_reference_cycle_through_an_action_terminates(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        visitors = Cohort.objects.create(team=self.team, name="visitors", filters=_filters(PLAN))
        action = create_action(
            team_id=self.team.pk,
            name="visits",
            steps_json=[{"event": "$pageview", "properties": [_includes(visitors)]}],
        )
        Cohort.objects.filter(pk=visitors.pk).update(filters=_filters(PLAN, _on_action(action.id)))

        response = self._create(_filters(_includes(visitors)))

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())

    def test_include_a_cohort_with_a_legacy_precalculated_cohort_reference(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        earners = Cohort.objects.create(team=self.team, name="earners", filters=_filters(SALARY))
        legacy = Cohort.objects.create(
            team=self.team,
            name="legacy",
            groups=[{"properties": [{"key": "id", "type": "precalculated-cohort", "value": earners.pk}]}],
        )

        response = self._create(_filters(_includes(legacy)))

        self._assert_refused(response, "'earners'", "salary")

    def test_rename_resending_flat_criteria_in_editor_groups(self):
        self._restrict("salary", PropertyDefinition.Type.PERSON)
        cohort = Cohort.objects.create(
            team=self.team, name="earners", filters={"properties": {"type": "AND", "values": [SALARY, PLAN]}}
        )
        editor_filters = {
            "properties": {
                "type": "AND",
                "values": [{"type": "AND", "values": [SALARY]}, {"type": "AND", "values": [PLAN]}],
            }
        }

        response = self._patch(cohort, {"name": "renamed", "filters": editor_filters})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
