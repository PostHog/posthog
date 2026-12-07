from collections.abc import Callable
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from rest_framework import status

from posthog.api.event_definition import DEFINITION_USAGE_SECTION_FLAG
from posthog.constants import AvailableFeature
from posthog.models import Team
from posthog.models.organization import OrganizationMembership
from posthog.resource_references.contracts import ResourceReferenceType
from posthog.taxonomy.event_references import REFERENCE_CAP, take_round_robin

from products.access_control.backend.facade.testing import create_access_control
from products.actions.backend.facade.testing import create_action
from products.cdp.backend.facade.models import HogFunction
from products.cohorts.backend.facade.testing import create_cohort_for_test
from products.event_definitions.backend.facade.testing import create_event_definition
from products.experiments.backend.facade.testing import create_experiment, create_saved_metric, link_saved_metric
from products.feature_flags.backend.facade.testing import create_flag_for_test
from products.product_analytics.backend.facade.models import Insight
from products.surveys.backend.facade.testing import create_survey_for_test
from products.workflows.backend.facade.testing import create_workflow_for_test

EVENT = "signed up"
OTHER_EVENT = "logged in"


def _events_node(event: str) -> dict[str, Any]:
    return {"kind": "EventsNode", "event": event, "name": event}


def _actions_node(action_id: int) -> dict[str, Any]:
    return {"kind": "ActionsNode", "id": action_id}


class _Fixtures:
    """Builds the resources of one type for a test. Each builder returns the ids the response must list."""

    def __init__(self) -> None:
        self.counter = 0

    def _name(self) -> str:
        self.counter += 1
        return f"resource {self.counter}"

    def insight(self, team: Team, *, node: dict[str, Any], gone: bool = False) -> list[str]:
        insight = Insight.objects.create(
            team=team,
            name=self._name(),
            saved=True,
            deleted=gone,
            query={"kind": "InsightVizNode", "source": {"kind": "TrendsQuery", "series": [node]}},
        )
        return [insight.short_id]

    def experiment(self, team: Team, *, node: dict[str, Any], gone: bool = False) -> list[str]:
        def flag() -> int:
            return create_flag_for_test(team_id=team.id, key=f"flag-{self._name()}".replace(" ", "-"))

        metric = {"kind": "ExperimentMetric", "metric_type": "mean", "source": node}
        if gone:
            create_experiment(
                team_id=team.id, feature_flag_id=flag(), name=self._name(), metrics=[metric], deleted=True
            )
            create_experiment(
                team_id=team.id, feature_flag_id=flag(), name=self._name(), metrics=[metric], archived=True
            )
            return []
        inline = create_experiment(team_id=team.id, feature_flag_id=flag(), name=self._name(), metrics=[metric])
        secondary = create_experiment(
            team_id=team.id, feature_flag_id=flag(), name=self._name(), metrics_secondary=[metric]
        )
        exposure_config = node if node["kind"] == "ActionsNode" else {**node, "kind": "ExperimentEventExposureConfig"}
        exposure = create_experiment(
            team_id=team.id,
            feature_flag_id=flag(),
            name=self._name(),
            exposure_criteria={"exposure_config": {**exposure_config, "properties": []}},
        )
        activation = create_experiment(
            team_id=team.id,
            feature_flag_id=flag(),
            name=self._name(),
            exposure_criteria={"activation_config": {**exposure_config, "properties": []}},
        )
        through_shared_metric = create_experiment(team_id=team.id, feature_flag_id=flag(), name=self._name())
        link_saved_metric(
            experiment_id=through_shared_metric,
            saved_metric_id=create_saved_metric(team_id=team.id, name=self._name(), query=metric),
        )
        return [str(inline), str(secondary), str(exposure), str(activation), str(through_shared_metric)]

    def shared_metric(self, team: Team, *, node: dict[str, Any], gone: bool = False) -> list[str]:
        if gone:
            # A shared metric is deleted for good, so no row is left to leave out.
            return []
        metric = {"kind": "ExperimentMetric", "metric_type": "funnel", "series": [node]}
        return [str(create_saved_metric(team_id=team.id, name=self._name(), query=metric))]

    def action(self, team: Team, *, event: str, gone: bool = False) -> list[str]:
        action = create_action(team=team, name=self._name(), steps_json=[{"event": event}], deleted=gone)
        return [str(action.id)]

    def cohort(self, team: Team, *, node: dict[str, Any], gone: bool = False) -> list[str]:
        if node["kind"] == "EventsNode":
            behavioral = {"event_type": "events", "key": node["event"]}
            sequence = {"seq_event_type": "events", "seq_event": node["event"]}
        else:
            behavioral = {"event_type": "actions", "key": node["id"]}
            sequence = {"seq_event_type": "actions", "seq_event": node["id"]}
        ids = []
        for condition in (
            {"type": "behavioral", "value": "performed_event", **behavioral},
            {
                "type": "behavioral",
                "value": "performed_event_sequence",
                "event_type": "events",
                "key": OTHER_EVENT,
                **sequence,
            },
        ):
            cohort_id = create_cohort_for_test(
                team_id=team.id,
                name=self._name(),
                deleted=gone,
                filters={"properties": {"type": "AND", "values": [{"type": "AND", "values": [condition]}]}},
            )
            ids.append(str(cohort_id))
        legacy_group = {"event_id": node["event"]} if node["kind"] == "EventsNode" else {"action_id": node["id"]}
        legacy_id = create_cohort_for_test(
            team_id=team.id, name=self._name(), deleted=gone, filters={}, groups=[{**legacy_group, "days": 7}]
        )
        ids.append(str(legacy_id))
        return [] if gone else ids

    def hog_function(self, team: Team, *, node: dict[str, Any], gone: bool = False) -> list[str]:
        filters = (
            {"events": [{"id": node["event"], "type": "events"}]}
            if node["kind"] == "EventsNode"
            else {"actions": [{"id": str(node["id"]), "type": "actions"}]}
        )
        hog_function = HogFunction.objects.create(team=team, name=self._name(), deleted=gone, filters=filters)
        return [] if gone else [str(hog_function.id)]

    def workflow(self, team: Team, *, node: dict[str, Any], gone: bool = False) -> list[str]:
        filters = (
            {"events": [{"id": node["event"], "type": "events"}]}
            if node["kind"] == "EventsNode"
            else {"actions": [{"id": node["id"], "type": "actions"}]}
        )
        trigger = {"type": "event", "filters": filters}
        status_value = "archived" if gone else "active"
        in_trigger_step = create_workflow_for_test(
            team_id=team.id,
            name=self._name(),
            status=status_value,
            actions=[{"id": "trigger_node", "type": "trigger", "config": trigger}],
        )
        in_legacy_trigger = create_workflow_for_test(
            team_id=team.id, name=self._name(), status=status_value, trigger=trigger, actions=[]
        )
        other_trigger = {"type": "event", "filters": {"events": [{"id": OTHER_EVENT, "type": "events"}]}}
        in_wait_step = create_workflow_for_test(
            team_id=team.id,
            name=self._name(),
            status=status_value,
            actions=[
                {"id": "trigger_node", "type": "trigger", "config": other_trigger},
                {"id": "wait_node", "type": "wait_until_condition", "config": {"events": [{"filters": filters}]}},
            ],
        )
        return [] if gone else [in_trigger_step.id, in_legacy_trigger.id, in_wait_step.id]

    def _display_conditions(self, node: dict[str, Any]) -> list[dict[str, Any]]:
        if node["kind"] == "ActionsNode":
            return [{"actions": {"values": [{"id": node["id"], "name": "an action"}]}}]
        return [
            {"events": {"values": [{"name": node["event"]}]}},
            {"cancelEvents": {"values": [{"name": node["event"]}]}},
        ]

    def survey(self, team: Team, *, node: dict[str, Any], gone: bool = False) -> list[str]:
        ids = []
        for conditions in self._display_conditions(node):
            ids.append(create_survey_for_test(team_id=team.id, name=self._name(), archived=gone, conditions=conditions))
        return [] if gone else ids


Builder = Callable[..., list[str]]


def _builders(fixtures: _Fixtures) -> dict[ResourceReferenceType, Builder]:
    return {
        ResourceReferenceType.INSIGHT: fixtures.insight,
        ResourceReferenceType.EXPERIMENT: fixtures.experiment,
        ResourceReferenceType.SHARED_METRIC: fixtures.shared_metric,
        ResourceReferenceType.COHORT: fixtures.cohort,
        ResourceReferenceType.HOG_FUNCTION: fixtures.hog_function,
        ResourceReferenceType.WORKFLOW: fixtures.workflow,
        ResourceReferenceType.SURVEY: fixtures.survey,
    }


class TestEventReferences(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        flag = patch(
            "posthog.api.event_definition.posthoganalytics.feature_enabled",
            side_effect=lambda key, *args, **kwargs: key == DEFINITION_USAGE_SECTION_FLAG,
        )
        self.feature_enabled = flag.start()
        self.addCleanup(flag.stop)
        self.fixtures = _Fixtures()
        self.definition_id = create_event_definition(team_id=self.team.id, project_id=self.team.project_id, name=EVENT)
        self.other_team = Team.objects.create(organization=self.organization, name="Other project")

    def _references(self, **headers: str) -> list[dict[str, Any]]:
        response = self.client.get(
            f"/api/projects/{self.team.id}/event_definitions/{self.definition_id}/references/", headers=headers
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        return response.json()

    def _ids_of(self, reference_type: ResourceReferenceType) -> set[str]:
        return {ref["id"] for ref in self._references() if ref["type"] == reference_type.value}

    def test_is_not_found_while_the_flag_is_off(self) -> None:
        self.fixtures.insight(self.team, node=_events_node(EVENT))
        self.feature_enabled.side_effect = lambda key, *args, **kwargs: False

        response = self.client.get(f"/api/projects/{self.team.id}/event_definitions/{self.definition_id}/references/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("insight", "/insights/{}"),
            ("experiment", "/experiments/{}"),
            ("shared_metric", "/experiments/shared-metrics/{}"),
            ("cohort", "/cohorts/{}"),
            ("hog_function", "/functions/{}"),
            ("workflow", "/workflows/{}/workflow"),
            ("survey", "/surveys/{}"),
        ]
    )
    def test_lists_resources_that_use_the_event_directly_or_through_an_action(
        self, type_value: str, url_template: str
    ) -> None:
        build = _builders(self.fixtures)[ResourceReferenceType(type_value)]
        action = create_action(team=self.team, name="Signed up action", steps_json=[{"event": EVENT}])

        direct = build(self.team, node=_events_node(EVENT))
        through_action = build(self.team, node=_actions_node(action.id))
        build(self.team, node=_events_node(EVENT), gone=True)
        build(self.other_team, node=_events_node(EVENT))
        build(self.team, node=_events_node(OTHER_EVENT))

        listed = {(ref["id"], ref["url"]) for ref in self._references() if ref["type"] == type_value}
        self.assertEqual(listed, {(id, url_template.format(id)) for id in [*direct, *through_action]})

    def test_lists_actions_with_a_step_on_the_event(self) -> None:
        live = self.fixtures.action(self.team, event=EVENT)
        self.fixtures.action(self.team, event=EVENT, gone=True)
        self.fixtures.action(self.other_team, event=EVENT)
        self.fixtures.action(self.team, event=OTHER_EVENT)

        self.assertEqual(
            {(ref["id"], ref["url"]) for ref in self._references() if ref["type"] == "action"},
            {(id, f"/data-management/actions/{id}") for id in live},
        )

    def test_shows_the_creator(self) -> None:
        [short_id] = self.fixtures.insight(self.team, node=_events_node(EVENT))
        Insight.objects.filter(short_id=short_id).update(created_by=self.user)

        [reference] = self._references()

        self.assertEqual(reference["created_by"]["id"], self.user.id)

    def test_query_count_does_not_grow_with_the_number_of_resources(self) -> None:
        action = create_action(team=self.team, name="Signed up action", steps_json=[{"event": EVENT}])
        builders = _builders(self.fixtures)

        def add_one_of_each() -> None:
            for build in builders.values():
                build(self.team, node=_events_node(EVENT))
                build(self.team, node=_actions_node(action.id))

        def count_queries() -> int:
            with CaptureQueriesContext(connection) as queries:
                self._references()
            return len(queries)

        add_one_of_each()
        # The first request fills per-process caches, which the later ones only read.
        count_queries()
        queries_with_few = count_queries()
        add_one_of_each()
        add_one_of_each()
        queries_with_more = count_queries()

        self.assertEqual(queries_with_few, queries_with_more)

    def test_caps_the_list_and_keeps_every_type(self) -> None:
        for _ in range(REFERENCE_CAP):
            self.fixtures.insight(self.team, node=_events_node(EVENT))
        [cohort_id, *_] = self.fixtures.cohort(self.team, node=_events_node(EVENT))

        references = self._references()

        self.assertEqual(len(references), REFERENCE_CAP)
        self.assertIn(("cohort", cohort_id), {(ref["type"], ref["id"]) for ref in references})

    def test_leaves_out_resources_the_viewer_cannot_see(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        [visible] = self.fixtures.insight(self.team, node=_events_node(EVENT))
        [hidden] = self.fixtures.insight(self.team, node=_events_node(EVENT))
        create_access_control(
            team_id=self.team.id,
            resource="insight",
            resource_id=str(Insight.objects.get(short_id=hidden).id),
            access_level="none",
        )
        denied_environment = Team.objects.create(organization=self.organization, project=self.team.project)
        self.fixtures.insight(denied_environment, node=_events_node(EVENT))
        create_access_control(
            team_id=denied_environment.id,
            resource="project",
            resource_id=str(denied_environment.id),
            access_level="none",
        )
        member = self._create_user("member@posthog.com", level=OrganizationMembership.Level.MEMBER)
        self.client.force_login(member)

        self.assertEqual(self._ids_of(ResourceReferenceType.INSIGHT), {visible})

    def test_lists_only_the_types_an_api_token_can_read(self) -> None:
        self.fixtures.insight(self.team, node=_events_node(EVENT))
        cohort_ids = self.fixtures.cohort(self.team, node=_events_node(EVENT))
        token = self.create_personal_api_key_with_scopes(["event_definition:read", "cohort:read"])
        self.client.logout()

        references = self._references(authorization=f"Bearer {token}")

        self.assertEqual({(ref["type"], ref["id"]) for ref in references}, {("cohort", id) for id in cohort_ids})


class TestTakeRoundRobin(SimpleTestCase):
    @parameterized.expand(
        [
            ("under the cap keeps everything", [["a1", "a2"], ["b1"]], 5, [["a1", "a2"], ["b1"]]),
            ("a big group cannot crowd out a small one", [["a1", "a2", "a3"], ["b1"]], 2, [["a1"], ["b1"]]),
            (
                "the remainder goes to groups that still have items",
                [["a1", "a2", "a3"], ["b1"], []],
                3,
                [["a1", "a2"], ["b1"], []],
            ),
            ("a zero cap takes nothing", [["a1"]], 0, [[]]),
        ]
    )
    def test_take_round_robin(self, _name: str, groups: list[list[str]], cap: int, expected: list[list[str]]) -> None:
        self.assertEqual(take_round_robin(groups, cap), expected)
