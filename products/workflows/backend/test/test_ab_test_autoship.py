from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core import mail
from django.core.cache import cache
from django.db import OperationalError
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework.exceptions import APIException, PermissionDenied

from posthog.schema import CachedExperimentQueryResponse, ExperimentStatsBaseValidated, ExperimentVariantResultBayesian

from posthog.clickhouse.query_tagging import Feature, get_query_tags
from posthog.constants import AvailableFeature
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User

from products.access_control.backend.facade.testing import create_access_control
from products.approvals.backend.exceptions import ApprovalRequired, PolicyConflict
from products.experiments.backend.facade.experiments import get_experiment
from products.workflows.backend.models import HogFlow
from products.workflows.backend.services.ab_test_autoship import MetricResult, autoship_workflow_ab_tests, pick_winner
from products.workflows.backend.services.ab_tests import ab_test_metrics_hash
from products.workflows.backend.tasks.ab_tests import (
    SCAN_LOCK_KEY,
    autoship_workflow_ab_tests_task,
    notify_workflow_ab_test_shipped,
)
from products.workflows.backend.tests.fakes.fake_capture import properties_of, recorded_analytics_events

DAY = timedelta(days=1)
MODULE = "products.workflows.backend.services.ab_test_autoship"


def _test_wins(exposures: int) -> MetricResult:
    return MetricResult(exposures=exposures, significant=True, test_higher=True)


TEST_WINS = _test_wins(1000)
CONTROL_WINS = MetricResult(exposures=1000, significant=True, test_higher=False)
UNCLEAR = MetricResult(exposures=1000, significant=False, test_higher=True)
# Guardrails where a higher rate is worse, as for bounces.
MORE_FOR_TEST = replace(TEST_WINS, harm=True)
MORE_FOR_CONTROL = replace(CONTROL_WINS, harm=True)


class TestPickWinner(SimpleTestCase):
    @parameterized.expand(
        [
            ("before the early floor", 23, 0, TEST_WINS, [], None),
            ("early floor with 1,000 per variant", 24, 0, TEST_WINS, [], "test"),
            ("too few for the early floor before a week", 6 * 24, 0, _test_wins(999), [], None),
            ("weekly floor with 100 per variant", 7 * 24, 0, _test_wins(100), [], "test"),
            ("under 100 per variant after a week", 30 * 24, 0, _test_wins(99), [], None),
            ("judging window longer than the early floor", 5 * 24, 6 * 24, TEST_WINS, [], None),
            ("judging window waited out", 6 * 24, 6 * 24, TEST_WINS, [], "test"),
            ("judging window longer than the weekly floor", 9 * 24, 10 * 24, _test_wins(100), [], None),
            ("primary not significant", 48, 0, UNCLEAR, [], None),
            ("control wins", 48, 0, CONTROL_WINS, [], "control"),
            ("primary to lower drops for the challenger", 48, 0, MORE_FOR_CONTROL, [], "test"),
            ("guardrail worse for the test winner", 48, 0, TEST_WINS, [UNCLEAR, MORE_FOR_TEST], None),
            ("guardrail worse for the control winner", 48, 0, CONTROL_WINS, [MORE_FOR_CONTROL], None),
            ("guardrail better for the winner", 48, 0, TEST_WINS, [MORE_FOR_CONTROL], "test"),
            ("guardrail not significant", 48, 0, TEST_WINS, [UNCLEAR], "test"),
            ("a metric to raise drops for the winner", 48, 0, TEST_WINS, [CONTROL_WINS], None),
            ("a metric to raise rises for the winner", 48, 0, TEST_WINS, [TEST_WINS], "test"),
        ]
    )
    def test_ships_only_past_a_floor_and_the_window_with_no_worse_guardrail(
        self,
        _name: str,
        age_hours: int,
        window_hours: int,
        primary: MetricResult,
        guardrails: list[MetricResult],
        expected: str | None,
    ) -> None:
        winner = pick_winner(
            age=timedelta(hours=age_hours), window=timedelta(hours=window_hours), primary=primary, guardrails=guardrails
        )
        assert winner == expected


def _response(
    significant: bool, sparse: bool = False, interval: list[float] | None = None
) -> CachedExperimentQueryResponse:
    interval = interval or [0.1, 0.3]
    # Too few events in an arm, as with rare complaints, makes Experiments skip inference and return no interval.
    control_sum, test_sum = (0, 50) if sparse else (100, 150)
    # The runner answers from its cache in the mode the job uses.
    return CachedExperimentQueryResponse(
        cache_key="key",
        is_cached=True,
        last_refresh=timezone.now(),
        next_allowed_client_refresh=timezone.now(),
        timezone="UTC",
        baseline=ExperimentStatsBaseValidated(key="control", number_of_samples=1500, sum=control_sum, sum_squares=100),
        variant_results=[
            ExperimentVariantResultBayesian(
                key="test",
                number_of_samples=1500,
                sum=test_sum,
                sum_squares=150,
                significant=significant,
                credible_interval=None if sparse else interval if significant else [-0.1, 0.3],
            )
        ],
    )


class TestAutoshipWorkflowABTests(APIBaseTest):
    def _experiment(self) -> int:
        response = self.client.post(
            f"/api/projects/{self.team.id}/experiments/",
            {
                "name": "Workflow test",
                "feature_flag_key": "workflow-ab-test",
                "allow_unknown_events": True,
                "parameters": {
                    "feature_flag_variants": [
                        {"key": "control", "split_percent": 50},
                        {"key": "test", "split_percent": 50},
                    ]
                },
                "metrics": [
                    {
                        "kind": "ExperimentMetric",
                        "metric_type": "funnel",
                        "name": "primary",
                        "series": [{"kind": "EventsNode", "event": "$workflows_email_link_clicked"}],
                        "conversion_window": 1,
                        "conversion_window_unit": "day",
                    }
                ],
                "metrics_secondary": [
                    {
                        "kind": "ExperimentMetric",
                        "metric_type": "funnel",
                        "name": "Bounces",
                        "goal": "decrease",
                        "series": [{"kind": "EventsNode", "event": "$workflows_email_bounced"}],
                    }
                ],
                "start_date": (timezone.now() - 3 * DAY).isoformat(),
            },
            format="json",
        )
        assert response.status_code == 201, response.json()
        return response.json()["id"]

    def _flow(self, experiment_id: int, *, holdout: bool) -> None:
        # Go-live stores a hash of the metrics it launched with.
        experiment = get_experiment(team=self.team, experiment_id=experiment_id)
        assert experiment is not None
        metrics_hash = ab_test_metrics_hash(experiment.metrics or [], experiment.metrics_secondary or [])
        # Control sends an email, and the test branch either sends its own or goes straight to the exit.
        actions: list[dict[str, Any]] = [
            {"id": "trigger", "type": "trigger", "config": {}},
            {
                "id": "split",
                "type": "ab_test",
                "config": {"experiment_id": experiment_id, "holdout": holdout, "metrics_hash": metrics_hash},
            },
            {"id": "email_a", "type": "function_email", "config": {}},
            {"id": "email_b", "type": "function_email", "config": {}},
            {"id": "exit", "type": "exit", "config": {}},
        ]
        edges = [
            {"from": "trigger", "to": "split", "type": "continue"},
            {"from": "split", "to": "email_a", "type": "branch", "index": 0},
            {"from": "split", "to": "exit" if holdout else "email_b", "type": "branch", "index": 1},
            {"from": "email_a", "to": "exit", "type": "continue"},
            {"from": "email_b", "to": "exit", "type": "continue"},
        ]
        HogFlow.objects.create(
            team=self.team,
            created_by=self.user,
            name="Onboarding",
            status=HogFlow.State.ACTIVE,
            trigger={"type": "event"},
            actions=actions,
            edges=edges,
        )

    @parameterized.expand(
        [
            ("ships the winner", True, False, "fine", False, "clear", "won"),
            ("a worse guardrail holds the winner back", True, False, "worse", False, "clear", None),
            (
                "an untested guardrail with enough harm holds the winner back",
                True,
                False,
                "sparse",
                False,
                "clear",
                None,
            ),
            ("a holdout skips the guardrails", True, True, "worse", False, "clear", "won"),
            ("a stopped test stays on control", True, False, "fine", True, "clear", "stopped_early"),
            ("the flag gate skips the project", False, False, "fine", False, "clear", None),
            (
                "a cached winner that fresh results don't confirm stays running",
                True,
                False,
                "fine",
                False,
                "stale",
                None,
            ),
            (
                "a cached control winner that fresh results flip to the challenger stays running",
                True,
                False,
                "fine",
                False,
                "flipped",
                None,
            ),
            ("a primary goal edited after launch stays running", True, False, "fine", False, "edited", None),
            (
                "a decisive lift whose interval crosses zero ships the challenger",
                True,
                False,
                "fine",
                False,
                "decisive",
                "won",
            ),
        ]
    )
    def test_autoship(
        self,
        _name: str,
        flag_on: bool,
        holdout: bool,
        guardrail: str,
        stopped: bool,
        primary: str,
        expected_conclusion: str | None,
    ) -> None:
        experiment_id = self._experiment()
        self._flow(experiment_id, holdout=holdout)
        if stopped:
            response = self.client.post(
                f"/api/projects/{self.team.id}/experiments/{experiment_id}/ship_variant/",
                {"variant_key": "control", "conclusion": "stopped_early"},
                format="json",
            )
            assert response.status_code == 200, response.json()
        if primary == "edited":
            experiment = get_experiment(team=self.team, experiment_id=experiment_id)
            assert experiment is not None and experiment.metrics
            response = self.client.patch(
                f"/api/projects/{self.team.id}/experiments/{experiment_id}/",
                {"metrics": [{**experiment.metrics[0], "goal": "decrease"}]},
                format="json",
            )
            assert response.status_code == 200, response.json()

        features = set()

        def runner(*, query: Any, team: Any) -> MagicMock:
            def run(execution_mode: ExecutionMode) -> CachedExperimentQueryResponse:
                features.add(get_query_tags().feature)
                if query.metric.name == "primary" and primary == "flipped":
                    fresh = execution_mode == ExecutionMode.CALCULATE_BLOCKING_ALWAYS
                    return _response(True, interval=[0.1, 0.3] if fresh else [-0.3, -0.1])
                if query.metric.name == "primary":
                    significant = not (primary == "stale" and execution_mode == ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
                    return _response(significant, interval=[-0.02, 0.32] if primary == "decisive" else None)
                return _response(guardrail == "worse", sparse=guardrail == "sparse")

            return MagicMock(run=run)

        with (
            patch(f"{MODULE}.ab_tests_enabled", return_value=flag_on),
            patch("products.experiments.backend.facade.queries.ExperimentQueryRunner", side_effect=runner),
            recorded_analytics_events() as events,
        ):
            list(autoship_workflow_ab_tests(timezone.now()))

        shipped = [
            {key: event.get(key) for key in ("experiment_id", "variant", "holdout", "refused", "days_running")}
            for event in properties_of(events, "workflow ab test shipped")
        ]
        won = {
            "experiment_id": experiment_id,
            "variant": "test",
            "holdout": holdout,
            "refused": False,
            "days_running": 3,
        }
        # The edit flips the goal, so control wins, and the changed metrics hash refuses the ship.
        refused = {**won, "variant": "control", "refused": True}
        assert shipped == ([won] if expected_conclusion == "won" else [refused] if primary == "edited" else [])
        # Untagged queries lose their attribution in ClickHouse.
        assert features <= {Feature.AB_TEST_AUTOSHIP}
        experiment = self.client.get(f"/api/projects/{self.team.id}/experiments/{experiment_id}/").json()
        assert experiment["conclusion"] == expected_conclusion
        variants = experiment["feature_flag"]["filters"]["multivariate"]["variants"]
        served = {variant["key"]: variant["rollout_percentage"] for variant in variants}
        if expected_conclusion == "won":
            assert served == {"control": 0, "test": 100}
        elif expected_conclusion is None:
            assert served == {"control": 50, "test": 50}

    @parameterized.expand(
        [
            ("lost flag access tells the creator and stops", PermissionDenied(), True),
            (
                "an approval policy tells the creator and stops",
                ApprovalRequired(change_request=None, message="Needs approval", required_approvers={}),
                True,
            ),
            (
                "overlapping approval policies tell the creator and stop",
                PolicyConflict(conflicting_policies=[], message="Split the change", guidance=""),
                True,
            ),
            ("a database error ships on the next run", OperationalError(), False),
            ("a server error ships on the next run", APIException(), False),
            ("a creator who lost the project stops without a notice", None, True, False),
        ]
    )
    @override_settings(EMAIL_HOST="localhost")
    def test_a_failed_ship(self, _name: str, error: Exception | None, refused: bool, has_project: bool = True) -> None:
        from products.experiments.backend.facade.lifecycle import ship_variant  # noqa: PLC0415

        experiment_id = self._experiment()
        self._flow(experiment_id, holdout=False)
        self.addCleanup(cache.clear)

        def runner(*, query: Any, team: Any) -> MagicMock:
            return MagicMock(run=MagicMock(return_value=_response(query.metric.name == "primary")))

        errors = [error] if error else []
        if not has_project:
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
            self.organization.save()
            create_access_control(
                team_id=self.team.id, resource="project", resource_id=str(self.team.id), access_level="none"
            )

        def ship(**kwargs: Any) -> Any:
            if errors:
                raise errors.pop()
            return ship_variant(**kwargs)

        with (
            patch(f"{MODULE}.ab_tests_enabled", return_value=True),
            patch("products.experiments.backend.facade.queries.ExperimentQueryRunner", side_effect=runner),
            patch("products.experiments.backend.facade.lifecycle.ship_variant", side_effect=ship),
            patch(f"{MODULE}.capture_exception") as capture,
        ):
            autoship_workflow_ab_tests_task()
            autoship_workflow_ab_tests_task()

        # A refusal tells the creator, and any other failure goes to error tracking.
        assert [call.args[0] for call in capture.call_args_list] == ([] if refused else [error])

        experiment = get_experiment(team=self.team, experiment_id=experiment_id)
        assert experiment is not None and experiment.conclusion == (None if refused else "won")
        subject = "Your A/B test in Onboarding has a winner" + (" to ship" if refused else "")
        assert [message.subject for message in mail.outbox] == ([subject] if has_project else [])

    def test_leaves_a_scan_that_is_already_running_alone(self) -> None:
        experiment_id = self._experiment()
        self._flow(experiment_id, holdout=False)
        cache.add(SCAN_LOCK_KEY, True)
        self.addCleanup(cache.clear)

        def runner(*, query: Any, team: Any) -> MagicMock:
            return MagicMock(run=MagicMock(return_value=_response(query.metric.name == "primary")))

        with (
            patch(f"{MODULE}.ab_tests_enabled", return_value=True),
            patch("products.experiments.backend.facade.queries.ExperimentQueryRunner", side_effect=runner),
        ):
            autoship_workflow_ab_tests_task()

        experiment = get_experiment(team=self.team, experiment_id=experiment_id)
        assert experiment is not None and experiment.conclusion is None

    def test_a_failed_flush_does_not_hide_the_scan_error(self) -> None:
        self.addCleanup(cache.clear)

        with (
            patch(
                "products.workflows.backend.tasks.ab_tests.autoship_workflow_ab_tests", side_effect=RuntimeError("scan")
            ),
            patch("posthoganalytics.flush", side_effect=ValueError("flush")) as flush,
            pytest.raises(RuntimeError, match="scan"),
        ):
            autoship_workflow_ab_tests_task()

        flush.assert_called_once()
        assert cache.get(SCAN_LOCK_KEY) is None

    @parameterized.expand([("a member", True), ("someone who left the organization", False)])
    @override_settings(EMAIL_HOST="localhost")
    def test_notifies_the_creator_only_while_they_are_a_member(self, _name: str, member: bool) -> None:
        creator = User.objects.create_and_join(self.organization, "creator@example.com", None)
        flow = HogFlow.objects.create(
            team=self.team, created_by=creator, name="Onboarding", status=HogFlow.State.ACTIVE, trigger={}, actions=[]
        )
        if not member:
            creator.organization_memberships.filter(organization=self.organization).delete()

        notify_workflow_ab_test_shipped(
            team_id=self.team.id, hog_flow_id=str(flow.id), experiment_id=1, variant="test", holdout=True
        )

        assert [message.subject for message in mail.outbox] == (
            ["Your A/B test in Onboarding has a winner"] if member else []
        )
        if member:
            message = mail.outbox[0]
            assert isinstance(message, mail.EmailMultiAlternatives)
            assert "The holdout sends nothing" in str(message.alternatives[0][0])
