"""Tests for experiments facade layer."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    BaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_flag_evaluations,
    flush_persons_and_events,
)
from unittest.mock import patch

from django.utils import timezone

from asgiref.sync import async_to_sync
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership
from posthog.models.organization import Organization
from posthog.models.team import Team
from posthog.models.team.team import DEPRECATED_ATTRS
from posthog.models.user import User
from posthog.test.db_context_capturing import capture_db_queries
from posthog.test.persons import create_person

from products.access_control.backend.facade.testing import create_access_control
from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.testing import create_action
from products.experiments.backend.cohort_references import cohort_ids
from products.experiments.backend.facade import (
    api,
    count_running_experiments_needing_flag_calls_in_events,
    create_experiment,
    feature_flags as feature_flags_facade,
)
from products.experiments.backend.facade.change_signals import connect_experiment_changed, experiment_changed
from products.experiments.backend.facade.cohorts import experiments_using_cohort
from products.experiments.backend.facade.contracts import (
    CreateExperimentInput,
    DigestCompletedExperiment,
    DigestLaunchedExperiment,
    EndedExperiment,
    ExperimentAssistantContext,
    ExperimentChanged,
    ExperimentFlagVariantSplit,
    ExperimentValidationError,
    LinkedExperiment,
    StoredPrimaryResult,
    TeamExperimentsSettings,
    TeamExperimentsSettingsUpdate,
)
from products.experiments.backend.metric_calculation.config import build_primary_calculation_configs
from products.experiments.backend.models.experiment import (
    Experiment,
    ExperimentHoldout,
    ExperimentMetricResult,
    ExperimentSavedMetric,
    ExperimentToSavedMetric,
)
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSource,
)

PAGEVIEW_EXPOSURE = {
    "exposure_config": {"kind": "ExperimentEventExposureConfig", "event": "$pageview", "properties": []}
}


class TestCreateExperiment(APIBaseTest):
    """Tests for create_experiment facade function."""

    def test_create_experiment_minimal_fields(self):
        """Test creating experiment with only required fields."""
        input_dto = CreateExperimentInput(
            name="Test Experiment",
            feature_flag_key="test-flag",
        )

        result = create_experiment(team=self.team, user=self.user, input_dto=input_dto)

        # Verify DTO fields
        assert result.name == "Test Experiment"
        assert result.feature_flag_key == "test-flag"
        assert result.is_draft is True
        assert result.description is None or result.description == ""

        # Verify model was created
        from products.experiments.backend.models.experiment import Experiment

        experiment = Experiment.objects.get(id=result.id)
        assert experiment.name == "Test Experiment"
        assert experiment.feature_flag.key == "test-flag"
        assert experiment.feature_flag_rule_id is None
        assert experiment.feature_flag_rule_snapshot is None

    def test_create_experiment_with_description(self):
        """Test creating experiment with description."""
        input_dto = CreateExperimentInput(
            name="Test Experiment",
            feature_flag_key="test-flag-2",
            description="Testing the facade layer",
        )

        result = create_experiment(team=self.team, user=self.user, input_dto=input_dto)

        assert result.description == "Testing the facade layer"

    def test_create_experiment_with_experiment_own_parameters(self):
        """parameters carries experiment-own keys (variant_notes) and is persisted verbatim."""
        input_dto = CreateExperimentInput(
            name="Test Experiment",
            feature_flag_key="test-flag-3",
            parameters={"variant_notes": {"control": "baseline", "test": "new checkout"}},
        )

        result = create_experiment(team=self.team, user=self.user, input_dto=input_dto)

        from products.experiments.backend.models.experiment import Experiment

        experiment = Experiment.objects.get(id=result.id)
        assert experiment.parameters == {"variant_notes": {"control": "baseline", "test": "new checkout"}}

    @time_machine.travel("2025-01-01 12:00:00", tick=False)
    def test_create_experiment_with_start_date(self):
        """Test creating launched (non-draft) experiment."""
        start_date = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
        input_dto = CreateExperimentInput(
            name="Test Experiment",
            feature_flag_key="test-flag-6",
            start_date=start_date,
        )

        result = create_experiment(team=self.team, user=self.user, input_dto=input_dto)

        assert result.is_draft is False
        assert result.start_date == start_date

    def test_create_experiment_with_metrics(self):
        """Test creating experiment with metrics."""
        input_dto = CreateExperimentInput(
            name="Test Experiment",
            feature_flag_key="test-flag-7",
            metrics=[
                {
                    "kind": "ExperimentMetric",
                    "metric_type": "mean",
                    "source": {"kind": "EventsNode", "event": "$pageview"},
                }
            ],
            allow_unknown_events=True,
        )

        result = create_experiment(team=self.team, user=self.user, input_dto=input_dto)

        # Verify experiment was created with metrics
        from products.experiments.backend.models.experiment import Experiment

        experiment = Experiment.objects.get(id=result.id)
        assert experiment.metrics is not None
        assert len(experiment.metrics) == 1

    def test_create_experiment_with_all_fields(self):
        """Test creating experiment with comprehensive field set."""
        input_dto = CreateExperimentInput(
            name="Comprehensive Test",
            feature_flag_key="test-flag-8",
            description="Full feature test",
            type="web",
            parameters={"minimum_detectable_effect": 5},
            metrics=[
                {
                    "kind": "ExperimentMetric",
                    "metric_type": "mean",
                    "source": {"kind": "EventsNode", "event": "$pageview"},
                }
            ],
            stats_config={"method": "bayesian"},
            exposure_criteria={"filter_test_accounts": True},
            archived=False,
            deleted=False,
            allow_unknown_events=True,
        )

        result = create_experiment(team=self.team, user=self.user, input_dto=input_dto)

        assert result.name == "Comprehensive Test"
        assert result.description == "Full feature test"

    def test_create_experiment_refuses_a_holdout_of_another_team(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        holdout = ExperimentHoldout.objects.create(team=other_team, created_by=self.user, name="Other team holdout")
        input_dto = CreateExperimentInput(name="Test Experiment", feature_flag_key="test-flag-9", holdout_id=holdout.id)

        with self.assertRaisesMessage(
            ExperimentValidationError, f"Holdout with id {holdout.id} does not exist for this team"
        ):
            create_experiment(team=self.team, user=self.user, input_dto=input_dto)

        assert not Experiment.objects.filter(team=self.team, name="Test Experiment").exists()


FLAG_CALLS = {"kind": "EventsNode", "event": "$feature_flag_called"}
FLAG_CALL_ACTION = {"kind": "ActionsNode", "id": "flag_call_action"}
DELETED_FLAG_CALL_ACTION = {"kind": "ActionsNode", "id": "deleted_flag_call_action"}
PAGEVIEW_ACTION = {"kind": "ActionsNode", "id": "pageview_action"}
PURCHASES = {"kind": "EventsNode", "event": "purchase"}


def _mean_metric(source: dict) -> dict:
    return {"kind": "ExperimentMetric", "metric_type": "mean", "source": source}


def _funnel_metric(*series: dict) -> dict:
    return {"kind": "ExperimentMetric", "metric_type": "funnel", "series": list(series)}


def _event_config(event: str) -> dict:
    return {"kind": "ExperimentEventExposureConfig", "event": event, "properties": []}


def _activation(config: dict) -> dict:
    return {"activation_config": config}


class TestExperimentsUsingCohort(BaseTest):
    @parameterized.expand(
        [
            ("number", 42, True),
            ("number_with_a_fraction", 42.0, True),
            ("decimal_string", "42", True),
            ("string_with_a_leading_zero", "042", False),
            ("string_with_spaces", " 42 ", False),
            ("string_with_a_fraction", "42.0", False),
            ("other_cohort", 43, False),
        ]
    )
    def test_finds_the_same_references_as_the_lifecycle_check(self, _name: str, value: Any, referenced: bool) -> None:
        metric = {
            "kind": "ExperimentMetric",
            "metric_type": "mean",
            "source": {
                "kind": "EventsNode",
                "event": "$pageview",
                "properties": [{"key": "id", "type": "cohort", "value": value}],
            },
        }
        flag = FeatureFlag.objects.create(team=self.team, key="cohort-reference-flag", created_by=self.user)
        experiment = Experiment.objects.create(
            team=self.team, feature_flag=flag, name="Cohort reference", metrics=[metric]
        )
        experiment.refresh_from_db()

        found_by_delete_check = bool(experiments_using_cohort(project_id=self.team.project_id, cohort_id=42))
        found_by_lifecycle_check = 42 in cohort_ids([experiment.metrics])

        assert (found_by_delete_check, found_by_lifecycle_check) == (referenced, referenced)


class TestCountRunningExperimentsNeedingFlagCallsInEvents(BaseTest):
    RUNNING = {"start_date": datetime(2026, 8, 1, tzinfo=UTC)}

    @parameterized.expand(
        [
            ("default_exposure_started_before_the_cutoff", {}, 0),
            (
                "explicit_flag_call_exposure",
                {"exposure_criteria": {"exposure_config": _event_config("$feature_flag_called")}},
                0,
            ),
            ("custom_exposure_event", {"exposure_criteria": PAGEVIEW_EXPOSURE}, 0),
            ("exposure_action_with_a_flag_call_step", {"exposure_criteria": {"exposure_config": FLAG_CALL_ACTION}}, 1),
            (
                "exposure_action_without_a_flag_call_step",
                {"exposure_criteria": {"exposure_config": PAGEVIEW_ACTION}},
                0,
            ),
            (
                "activation_on_flag_calls",
                {"exposure_criteria": _activation(_event_config("$feature_flag_called"))},
                1,
            ),
            ("activation_on_an_action_with_a_flag_call_step", {"exposure_criteria": _activation(FLAG_CALL_ACTION)}, 1),
            (
                "activation_on_another_event",
                {"exposure_criteria": _activation(_event_config("signed up"))},
                0,
            ),
            ("primary_metric_on_flag_calls", {"metrics": [_mean_metric(FLAG_CALLS)]}, 1),
            ("metric_on_a_deleted_flag_call_action", {"metrics": [_mean_metric(DELETED_FLAG_CALL_ACTION)]}, 1),
            (
                "secondary_funnel_step_on_a_flag_call_action",
                {"metrics_secondary": [_funnel_metric(PURCHASES, FLAG_CALL_ACTION)]},
                1,
            ),
            ("metric_on_another_event", {"metrics": [_mean_metric(PURCHASES)]}, 0),
            (
                "legacy_metric_on_flag_calls",
                {"metrics": [{"kind": "ExperimentTrendsQuery", "count_query": {"series": [FLAG_CALLS]}}]},
                0,
            ),
            (
                "invalid_exposure_criteria_with_a_metric_on_flag_calls",
                {
                    "exposure_criteria": {"exposure_config": {"kind": "ExperimentEventExposureConfig"}},
                    "metrics": [_mean_metric(FLAG_CALLS)],
                },
                1,
            ),
            ("saved_metric_on_flag_calls", {"saved_metric": _mean_metric(FLAG_CALLS)}, 1),
            (
                "rule_linked_with_a_metric_on_flag_calls",
                {"rule_linked": True, "metrics": [_mean_metric(FLAG_CALLS)]},
                1,
            ),
            (
                "activation_and_metric_count_once",
                {"exposure_criteria": _activation(FLAG_CALL_ACTION), "metrics": [_mean_metric(FLAG_CALLS)]},
                1,
            ),
            ("draft", {"start_date": None, "metrics": [_mean_metric(FLAG_CALLS)]}, 0),
            ("ended", {"end_date": datetime(2026, 8, 20, tzinfo=UTC), "metrics": [_mean_metric(FLAG_CALLS)]}, 0),
            ("archived", {"archived": True, "metrics": [_mean_metric(FLAG_CALLS)]}, 0),
            ("deleted", {"deleted": True, "metrics": [_mean_metric(FLAG_CALLS)]}, 0),
            ("another_organization", {"other_organization": True, "metrics": [_mean_metric(FLAG_CALLS)]}, 0),
        ]
    )
    def test_counts_running_experiments_that_read_flag_calls_without_the_exposure_copy(
        self, _name: str, setup: dict[str, Any], expected: int
    ) -> None:
        setup = {**self.RUNNING, **setup}
        team = (
            Team.objects.create(organization=Organization.objects.create(name="Other"), name="Other")
            if setup.pop("other_organization", False)
            else Team.objects.create(organization=self.organization, name="Second project")
        )
        action_ids = {
            "flag_call_action": create_action(
                team=team, name="Flag called", steps_json=[{"event": "$pageview"}, {"event": "$feature_flag_called"}]
            ).id,
            "deleted_flag_call_action": create_action(
                team=team, name="Deleted", steps_json=[{"event": "$feature_flag_called"}], deleted=True
            ).id,
            "pageview_action": create_action(team=team, name="Viewed", steps_json=[{"event": "$pageview"}]).id,
        }

        def with_action_ids(value: Any) -> Any:
            if isinstance(value, dict):
                if value.get("kind") == "ActionsNode":
                    return {**value, "id": action_ids[value["id"]]}
                return {key: with_action_ids(item) for key, item in value.items()}
            if isinstance(value, list):
                return [with_action_ids(item) for item in value]
            return value

        setup = with_action_ids(setup)
        saved_metric = setup.pop("saved_metric", None)
        rule_linked = setup.pop("rule_linked", False)
        flag = FeatureFlag.objects.create(team=team, key="experiment-flag", created_by=self.user)
        experiment = Experiment.objects.create(
            team=team,
            name="Experiment",
            feature_flag=flag,
            feature_flag_rule_id=uuid.uuid4() if rule_linked else None,
            feature_flag_rule_snapshot={"flag": {}, "rule": {}} if rule_linked else None,
            **setup,
        )
        if saved_metric is not None:
            ExperimentToSavedMetric.objects.create(
                experiment=experiment,
                saved_metric=ExperimentSavedMetric.objects.create(team=team, name="Saved", query=saved_metric),
                metadata={"type": "primary"},
            )

        assert count_running_experiments_needing_flag_calls_in_events(self.organization.id) == expected


@time_machine.travel("2026-10-14T12:00:00Z", tick=False)
class TestHighlightFacts(BaseTest):
    def _experiment(self, name: str, created_by: User | None = None, **fields: object) -> Experiment:
        flag = FeatureFlag.objects.create(team=self.team, key=f"flag-{uuid.uuid4().hex[:8]}", created_by=self.user)
        return Experiment.objects.create(
            team=self.team, name=name, feature_flag=flag, created_by=created_by or self.user, **fields
        )

    def test_lists_ended_experiments_without_a_conclusion(self) -> None:
        now = timezone.now()
        started = now - timedelta(days=30)
        ended_at = now - timedelta(days=1)
        listed = self._experiment("Pricing page layout", start_date=started, end_date=ended_at)
        self._experiment("Concluded", start_date=started, end_date=ended_at, conclusion="won")
        self._experiment("Ended long ago", start_date=started, end_date=now - timedelta(days=10))
        self._experiment("Archived", start_date=started, end_date=ended_at, archived=True)
        self._experiment("Deleted", start_date=started, end_date=ended_at, deleted=True)
        self._experiment("Still running", start_date=started)
        self._experiment(
            "Not yours", start_date=started, end_date=ended_at, created_by=self._create_user("other@example.com")
        )

        assert api.list_ended_experiments_without_conclusion(
            team_id=self.team.pk, user_id=self.user.pk, since=now - timedelta(days=7), limit=20
        ) == [EndedExperiment(id=listed.id, name="Pricing page layout", ended_at=ended_at)]

    @parameterized.expand(
        [("any start", None, ["Checkout copy", "Onboarding tips"]), ("a recent start", 67, ["Checkout copy"])]
    )
    def test_lists_running_experiments_that_started_in_the_window(
        self, _name: str, started_after_days: int | None, expected: list[str]
    ) -> None:
        now = timezone.now()
        listed = {
            experiment.name: experiment.feature_flag.key
            for experiment in (
                self._experiment("Onboarding tips", start_date=now - timedelta(days=80)),
                self._experiment("Checkout copy", start_date=now - timedelta(days=62)),
            )
        }
        self._experiment("Started recently", start_date=now - timedelta(days=10))
        self._experiment("Custom exposure", start_date=now - timedelta(days=62), exposure_criteria=PAGEVIEW_EXPOSURE)
        self._experiment(
            "Activation",
            start_date=now - timedelta(days=62),
            exposure_criteria={"activation_config": {"event": "signed up", "properties": []}},
        )
        self._experiment(
            "Filtered exposure",
            start_date=now - timedelta(days=62),
            exposure_criteria={
                "exposure_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": "$feature_flag_called",
                    "properties": [{"key": "plan", "value": ["paid"], "operator": "exact", "type": "person"}],
                }
            },
        )
        self._experiment(
            "Legacy criteria",
            start_date=now - timedelta(days=62),
            exposure_criteria={"multiple_variant_handling": "whatever_this_was"},
        )
        self._experiment("Draft")
        self._experiment("Ended", start_date=now - timedelta(days=80), end_date=now - timedelta(days=1))
        self._experiment(
            "Not yours", start_date=now - timedelta(days=80), created_by=self._create_user("other@example.com")
        )
        self._experiment(
            "On a flag rule",
            start_date=now - timedelta(days=62),
            feature_flag_rule_id=uuid.uuid4(),
            feature_flag_rule_snapshot={"flag": {}, "rule": {}},
        )

        found = api.list_running_experiments(
            team_id=self.team.pk,
            user_id=self.user.pk,
            started_after=None if started_after_days is None else now - timedelta(days=started_after_days),
            started_before=now - timedelta(days=60),
            limit=20,
        )

        assert [(e.name, e.flag_key) for e in found] == [(name, listed[name]) for name in expected]

    @parameterized.expand([("the root team", False), ("a child environment", True)])
    def test_names_only_the_experiments_the_user_can_view(self, _name: str, from_child: bool) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        shown = self._experiment("Checkout redesign")
        hidden_from_reader = self._experiment("Pricing copy")
        deleted = self._experiment("Deleted", deleted=True)
        other_team = Team.objects.create(organization=self.organization, name="Other")
        elsewhere = Experiment.objects.create(
            team=other_team,
            name="Elsewhere",
            feature_flag=FeatureFlag.objects.create(team=other_team, key="elsewhere", created_by=self.user),
            created_by=self.user,
        )
        create_access_control(
            team_id=self.team.id, resource="experiment", resource_id=str(hidden_from_reader.id), access_level="none"
        )

        child = Team.objects.create(organization=self.organization, project=self.team.project, parent_team=self.team)

        names = api.viewable_experiment_names(
            team=child if from_child else self.team,
            user=self._create_user("reader@example.com"),
            experiment_ids=[shown.id, hidden_from_reader.id, deleted.id, elsewhere.id],
        )

        assert names == {shown.id: "Checkout redesign"}

    def test_lists_own_running_experiments_with_any_exposure_newest_first(self) -> None:
        now = timezone.now()
        self._experiment("Onboarding tips", start_date=now - timedelta(days=80))
        self._experiment("Custom exposure", start_date=now - timedelta(days=2), exposure_criteria=PAGEVIEW_EXPOSURE)
        self._experiment("Checkout copy", start_date=now - timedelta(days=10))
        self._experiment("Draft")
        self._experiment("Ended", start_date=now - timedelta(days=30), end_date=now - timedelta(days=1))
        self._experiment("Archived", start_date=now - timedelta(days=30), archived=True)
        self._experiment("Deleted", start_date=now - timedelta(days=30), deleted=True)
        self._experiment(
            "Not yours", start_date=now - timedelta(days=5), created_by=self._create_user("other@example.com")
        )

        found = api.list_own_running_experiments(team_id=self.team.pk, user_id=self.user.pk, limit=2)

        assert [e.name for e in found] == ["Custom exposure", "Checkout copy"]


@time_machine.travel("2026-10-28T12:00:00Z", tick=False)
class TestConnectExperimentChanged(BaseTest):
    def test_receiver_gets_every_save_and_delete_inside_the_transaction(self) -> None:
        received: list[ExperimentChanged] = []

        def receiver(*, change: ExperimentChanged, **kwargs: object) -> None:
            received.append(change)

        connect_experiment_changed(receiver, dispatch_uid="test_connect_experiment_changed")
        self.addCleanup(experiment_changed.disconnect, dispatch_uid="test_connect_experiment_changed")

        flag = FeatureFlag.objects.create(team=self.team, key="checkout-flag", created_by=self.user)
        experiment = Experiment.objects.create(
            team=self.team, name="Checkout", description="Shorter checkout", feature_flag=flag
        )
        experiment_id = experiment.id
        experiment.deleted = True
        experiment.save()
        experiment.deleted = False
        experiment.archived = True
        experiment.save()
        experiment.delete()

        def change(*, created: bool, deleted: bool, archived: bool) -> ExperimentChanged:
            return ExperimentChanged(
                team_id=self.team.id,
                experiment_id=experiment_id,
                created=created,
                deleted=deleted,
                name="Checkout",
                description="Shorter checkout",
                archived=archived,
                created_at=timezone.now(),
                updated_at=timezone.now(),
            )

        # BaseTest never commits, so a receiver deferred to the commit would leave this list empty.
        assert received == [
            change(created=True, deleted=False, archived=False),
            change(created=False, deleted=True, archived=False),
            change(created=False, deleted=False, archived=True),
            change(created=False, deleted=True, archived=True),
        ]


class TestCountEnrolledPeople(ClickhouseTestMixin, BaseTest):
    def _ago(self, days: int) -> datetime:
        return timezone.now() - timedelta(days=days)

    @parameterized.expand(
        [("events", FlagEvaluationsMode.EVENTS), ("flag_evaluations", FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)]
    )
    def test_counts_people_who_got_a_variant_in_the_last_14_days(self, _name: str, mode: FlagEvaluationsMode) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization, defaults={"flag_evaluations_mode": mode}
        )
        calls = [
            ("checkout", "test", 2),
            ("checkout", "control", 3),
            ("checkout", "false", 2),
            ("checkout", "test", 20),
            ("other", "test", 2),
        ]
        for flag_key, response, days_ago in calls:
            distinct_id = str(uuid.uuid4())
            if mode == FlagEvaluationsMode.EVENTS:
                create_person(team=self.team, distinct_ids=[distinct_id])
                _create_event(
                    team=self.team,
                    event="$feature_flag_called",
                    distinct_id=distinct_id,
                    properties={"$feature_flag": flag_key, "$feature_flag_response": response},
                    timestamp=self._ago(days_ago),
                )
            else:
                _create_flag_evaluations(
                    self.team.pk, flag_key, timestamp=self._ago(days_ago), distinct_id=distinct_id, response=response
                )
        flush_persons_and_events()

        assert api.count_enrolled_people(team=self.team, user=self.user, flag_keys=["checkout"]) == {"checkout": 2}


_CHECKOUT = {"kind": "EventsNode", "event": "checkout"}


class TestGetStoredPrimaryResult(BaseTest):
    def _stored(
        self, metric: dict, stats_config: dict, baseline_sum: int, exposure_criteria: dict | None = None
    ) -> StoredPrimaryResult | None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="stored-result")
        experiment = Experiment.objects.create(
            team=self.team,
            feature_flag=flag,
            name="stored result",
            start_date=datetime(2026, 8, 1, tzinfo=UTC),
            stats_config=stats_config,
            exposure_criteria=exposure_criteria,
            metrics=[{"uuid": "m1", "kind": "ExperimentMetric", "name": "Checkout", "goal": "decrease", **metric}],
        )
        ExperimentMetricResult.objects.create(
            experiment=experiment,
            metric_uuid="m1",
            fingerprint=build_primary_calculation_configs(experiment)[0].calculation_key(),
            query_from=datetime(2026, 8, 1, tzinfo=UTC),
            query_to=datetime(2026, 8, 5, tzinfo=UTC),
            status=ExperimentMetricResult.Status.COMPLETED,
            completed_at=datetime(2026, 8, 5, tzinfo=UTC),
            result={
                "baseline": {"key": "control", "number_of_samples": 100, "sum": baseline_sum, "sum_squares": 20},
                "variant_results": [
                    {
                        "key": "test",
                        "method": "frequentist",
                        "number_of_samples": 50,
                        "sum": 15,
                        "sum_squares": 15,
                        "confidence_interval": [0.1, 0.4],
                        "significant": True,
                    }
                ],
            },
        )
        return api.get_stored_primary_result(team_id=self.team.pk, experiment_id=experiment.pk, user_id=self.user.pk)

    @parameterized.expand(
        [
            ("funnel", {"metric_type": "funnel", "series": [_CHECKOUT]}, 20, 0.25, True),
            ("thresholded_mean", {"metric_type": "mean", "threshold": 5, "source": _CHECKOUT}, 20, 0.25, True),
            ("negative_baseline_mean", {"metric_type": "mean", "source": _CHECKOUT}, -20, None, False),
        ]
    )
    def test_returns_the_current_stored_result_of_the_primary_metric(
        self, _name: str, metric: dict, baseline_sum: int, change: float | None, proportion: bool
    ) -> None:
        result = self._stored(metric, {"method": "frequentist"}, baseline_sum)

        assert result is not None
        assert (result.metric_name, result.proportion, result.goal) == ("Checkout", proportion, "decrease")
        assert result.baseline.mean == pytest.approx(baseline_sum / 100)
        assert (result.variants[0].mean, result.variants[0].significant) == (0.3, True)
        assert result.variants[0].change == (None if change is None else pytest.approx(change))

    def test_a_warehouse_native_result_goes_only_to_a_reader_of_its_connection(self) -> None:
        connection = ExternalDataSource.objects.create(
            team=self.team,
            source_id="bigquery",
            source_type="BigQuery",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        unit = {"unit_type": "customer", "id_namespace": "crm"}
        source = {
            "kind": "ExperimentWarehouseNativeNode",
            "connection_id": str(connection.id),
            "query": "SELECT customer_id AS entity_id, paid_at AS timestamp FROM payments",
            "unit": unit,
            "math": "total",
        }
        exposure_criteria = {
            "exposure_config": {
                "kind": "ExperimentWarehouseNativeExposureConfig",
                "connection_id": str(connection.id),
                "query": "SELECT customer_id AS entity_id, variant, exposed_at AS timestamp FROM exposures",
                "unit": unit,
            },
            "filterTestAccounts": False,
        }
        with patch(
            "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled", return_value=True
        ):
            assert self._stored({"metric_type": "mean", "source": source}, {}, 20, exposure_criteria) is not None
            experiment_id = Experiment.objects.get(name="stored result").pk
            # No reader, as in a background job, means no result.
            assert (
                api.get_stored_primary_result(team_id=self.team.pk, experiment_id=experiment_id, user_id=None) is None
            )

            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
                level=OrganizationMembership.Level.MEMBER
            )
            denied_connection = AccessControl.objects.create(
                team=self.team, resource="external_data_source", access_level="none"
            )
            assert (
                api.get_stored_primary_result(team_id=self.team.pk, experiment_id=experiment_id, user_id=self.user.pk)
                is None
            )

            # A member who may see the connection but not one of its tables is refused the same way.
            denied_connection.delete()
            table = DataWarehouseTable.objects.create(
                name="payments",
                format=DataWarehouseTable.TableFormat.Parquet,
                team=self.team,
                credential=DataWarehouseCredential.objects.create(access_key="x", access_secret="x", team=self.team),
                external_data_source=connection,
                url_pattern="s3://bucket/payments/*",
                columns={"id": "String"},
            )
            AccessControl.objects.create(
                team=self.team,
                resource="warehouse_table",
                resource_id=str(table.pk),
                access_level="none",
                organization_member=OrganizationMembership.objects.get(user=self.user, organization=self.organization),
            )
            # The flag `hogql-warehouse-access-control` turns on the per-table check of raw queries.
            with patch("posthog.hogql.direct_connection.feature_enabled_or_false", return_value=True):
                assert (
                    api.get_stored_primary_result(
                        team_id=self.team.pk, experiment_id=experiment_id, user_id=self.user.pk
                    )
                    is None
                )

    def test_returns_nothing_for_absolute_differences(self) -> None:
        stats_config = {"method": "frequentist", "frequentist": {"difference_type": "ABSOLUTE"}}

        assert self._stored({"metric_type": "funnel", "series": [_CHECKOUT]}, stats_config, 20) is None


class TestTeamHasLaunchedExperiments(BaseTest):
    @parameterized.expand(
        [
            ("draft", None, None, False, False, False),
            ("running", datetime(2026, 9, 1, tzinfo=UTC), None, False, False, True),
            ("stopped", datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 9, 20, tzinfo=UTC), False, False, True),
            ("deleted_still_counts", datetime(2026, 9, 1, tzinfo=UTC), None, True, False, True),
            ("another_team", datetime(2026, 9, 1, tzinfo=UTC), None, False, True, False),
        ]
    )
    def test_counts_running_and_stopped_experiments_of_the_team(
        self,
        _name: str,
        start_date: datetime | None,
        end_date: datetime | None,
        deleted: bool,
        other_team: bool,
        expected: bool,
    ) -> None:
        team = Team.objects.create(organization=self.organization, name="Other") if other_team else self.team
        flag = FeatureFlag.objects.create(team=team, key="experiment-flag", created_by=self.user)
        Experiment.objects.create(
            team=team, name="Experiment", feature_flag=flag, start_date=start_date, end_date=end_date, deleted=deleted
        )

        assert api.team_has_launched_experiments(self.team.id) is expected


class TestExperimentAssistantContext(BaseTest):
    def _create_experiment(self, team: Team, *, deleted: bool = False) -> Experiment:
        flag = FeatureFlag.objects.create(
            team=team,
            key="checkout",
            created_by=self.user,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 50},
                    ]
                }
            },
        )
        return Experiment.objects.create(
            team=team,
            name="Checkout test",
            description="Does the new checkout convert better?",
            feature_flag=flag,
            created_by=self.user,
            start_date=datetime(2026, 9, 1, tzinfo=UTC),
            conclusion="won",
            variants={"control": {"name": "Old checkout"}, "test": {}},
            stats_config={"method": "frequentist"},
            deleted=deleted,
        )

    @parameterized.expand([("by_id", True), ("by_flag_key", False)])
    def test_reads_the_experiment_with_its_flag(self, _name: str, by_id: bool) -> None:
        experiment = self._create_experiment(self.team)

        context = async_to_sync(api.aget_experiment_assistant_context)(
            self.team.id,
            experiment_id=experiment.id if by_id else None,
            feature_flag_key=None if by_id else "checkout",
        )

        assert context == ExperimentAssistantContext(
            id=experiment.id,
            team_id=self.team.id,
            created_by_id=self.user.id,
            name="Checkout test",
            description="Does the new checkout convert better?",
            type="product",
            start_date=datetime(2026, 9, 1, tzinfo=UTC),
            end_date=None,
            created_at=experiment.created_at,
            conclusion="won",
            conclusion_comment=None,
            stats_method="frequentist",
            variant_names={"control": "Old checkout", "test": "test"},
            feature_flag_key="checkout",
            feature_flag_variants=(
                ExperimentFlagVariantSplit(key="control", rollout_percentage=50),
                ExperimentFlagVariantSplit(key="test", rollout_percentage=50),
            ),
        )

    @parameterized.expand(
        [
            ("deleted", "own", "own", True),
            ("another_team", "other", "own", False),
            # Experiments save on the project's root team. An environment's id must not match them, because the
            # caller checks object access against its own team.
            ("environment_of_the_project", "own", "environment", False),
        ]
    )
    def test_does_not_read(self, _name: str, experiment_team: str, lookup_team: str, deleted: bool) -> None:
        teams = {
            "own": self.team,
            "other": Team.objects.create(organization=self.organization, name="Other"),
            "environment": Team.objects.create(organization=self.organization, name="Env", parent_team=self.team),
        }
        experiment = self._create_experiment(teams[experiment_team], deleted=deleted)
        aget_context = async_to_sync(api.aget_experiment_assistant_context)

        assert aget_context(teams[lookup_team].id, experiment_id=experiment.id) is None
        assert aget_context(teams[lookup_team].id, feature_flag_key="checkout") is None


class TestGetExperimentTeamId(BaseTest):
    def test_reads_the_team_of_any_experiment_including_a_deleted_one(self) -> None:
        other_team = Team.objects.create(organization=Organization.objects.create(name="Other"), name="Other")
        flag = FeatureFlag.objects.create(team=other_team, key="experiment-flag")
        experiment = Experiment.objects.create(team=other_team, name="Experiment", feature_flag=flag, deleted=True)

        assert api.get_experiment_team_id(experiment.id) == other_team.id
        assert api.get_experiment_team_id(-1) is None


class TestExperimentFlagIds(BaseTest):
    @parameterized.expand(
        [
            ("with_deleted", True, {"live", "archived", "deleted", "deleted_null", "listed_team"}),
            ("without_deleted", False, {"live", "archived", "listed_team"}),
        ]
    )
    def test_returns_the_flags_of_the_listed_teams_experiments(
        self, _name: str, include_deleted: bool, expected: set[str]
    ) -> None:
        listed_team = Team.objects.create(organization=self.organization, name="Listed")
        unlisted_team = Team.objects.create(organization=self.organization, name="Unlisted")
        flag_ids: dict[str, int] = {}
        for key, team, deleted, archived in [
            ("live", self.team, False, False),
            ("archived", self.team, False, True),
            ("deleted", self.team, True, False),
            ("deleted_null", self.team, None, False),
            ("listed_team", listed_team, False, False),
            ("unlisted_team", unlisted_team, False, False),
        ]:
            flag = FeatureFlag.objects.create(team=team, key=key, created_by=self.user)
            Experiment.objects.create(team=team, name=key, feature_flag=flag, deleted=deleted, archived=archived)
            flag_ids[key] = flag.id

        assert api.experiment_flag_ids([self.team.id, listed_team.id], include_deleted=include_deleted) == {
            flag_ids[key] for key in expected
        }


class TestFlagLiveExperiments(BaseTest):
    def test_lists_the_experiments_that_are_not_deleted_per_listed_flag(self) -> None:
        now = timezone.now()
        flag_ids: dict[str, int] = {}
        experiment_ids: dict[str, int] = {}
        for flag_key, name, start_date, end_date, deleted, archived in [
            ("running", "running", now, None, False, False),
            ("running", "draft on the same flag", None, None, False, False),
            ("stopped", "stopped", now - timedelta(days=1), now, False, False),
            ("archived", "archived", now, None, False, True),
            ("deleted", "deleted", now, None, True, False),
            ("deleted_null", "deleted_null", now, None, None, False),
            ("unlisted", "unlisted", now, None, False, False),
        ]:
            if flag_key not in flag_ids:
                flag_ids[flag_key] = FeatureFlag.objects.create(team=self.team, key=flag_key, created_by=self.user).id
            experiment_ids[name] = Experiment.objects.create(
                team=self.team,
                name=name,
                feature_flag_id=flag_ids[flag_key],
                start_date=start_date,
                end_date=end_date,
                deleted=deleted,
                archived=archived,
            ).id
        flag_ids["no_experiment"] = FeatureFlag.objects.create(team=self.team, key="none", created_by=self.user).id
        listed = {key: flag_id for key, flag_id in flag_ids.items() if key != "unlisted"}

        def linked(name: str, is_running: bool) -> LinkedExperiment:
            return LinkedExperiment(id=experiment_ids[name], name=name, is_running=is_running)

        experiments = api.live_experiments_by_flag(listed.values())

        assert {flag_id: set(linked_experiments) for flag_id, linked_experiments in experiments.items()} == {
            flag_ids["running"]: {linked("running", True), linked("draft on the same flag", False)},
            flag_ids["stopped"]: {linked("stopped", False)},
            flag_ids["archived"]: {linked("archived", True)},
        }
        assert {key: api.flag_has_live_experiment(flag_id) for key, flag_id in listed.items()} == {
            "running": True,
            "stopped": True,
            "archived": True,
            "deleted": False,
            "deleted_null": False,
            "no_experiment": False,
        }
        assert feature_flags_facade.flag_ids_with_live_experiment(listed.values(), using="default") == frozenset(
            flag_ids[key] for key in ("running", "stopped", "archived")
        )
        with self.assertNumQueries(0):
            assert feature_flags_facade.flag_ids_with_live_experiment([], using="default") == frozenset()


class TestDigestExperiments(BaseTest):
    def test_lists_the_experiments_launched_and_completed_in_the_period(self) -> None:
        period_start = datetime(2026, 10, 19, tzinfo=UTC)
        period_end = datetime(2026, 10, 26, tzinfo=UTC)
        day = timedelta(days=1)
        next_batch_team = Team.objects.create(organization=self.organization, name="Next batch")
        ids: dict[str, int] = {}
        for name, team, start_date, end_date, deleted in [
            ("started at the period start", self.team, period_start, None, False),
            ("started in the period", self.team, period_start + day, None, False),
            ("started at the period end", self.team, period_end, None, False),
            ("started and ended in the period", self.team, period_start + day, period_start + 2 * day, False),
            ("ended after the period", self.team, period_start + day, period_end + day, False),
            ("ended at the period start", self.team, period_start - 10 * day, period_start, False),
            ("ended at the period end", self.team, period_start - 10 * day, period_end, False),
            ("ended without a launch", self.team, None, period_start + 3 * day, False),
            ("deleted", self.team, period_start + day, None, True),
            ("launched in the next batch", next_batch_team, period_start + day, None, False),
            ("ended in the next batch", next_batch_team, period_start - 10 * day, period_end, False),
        ]:
            flag = FeatureFlag.objects.create(team=team, key=f"flag-{len(ids)}", created_by=self.user)
            experiment = Experiment.objects.create(
                team=team, name=name, feature_flag=flag, start_date=start_date, end_date=end_date, deleted=deleted
            )
            ids[name] = experiment.id
        batch = range(self.team.id, next_batch_team.id)

        launched = api.list_launched_experiments_for_digest(
            period_start=period_start, period_end=period_end, team_ids=batch
        )
        completed = api.list_completed_experiments_for_digest(
            period_start=period_start, period_end=period_end, team_ids=batch
        )

        assert sorted(launched, key=lambda experiment: experiment.id) == [
            DigestLaunchedExperiment(team_id=self.team.id, id=ids[name], name=name, start_date=start_date)
            for name, start_date in [
                ("started in the period", period_start + day),
                ("started at the period end", period_end),
                ("ended after the period", period_start + day),
                ("deleted", period_start + day),
            ]
        ]
        assert sorted(completed, key=lambda experiment: experiment.id) == [
            DigestCompletedExperiment(
                team_id=self.team.id, id=ids[name], name=name, start_date=start_date, end_date=end_date
            )
            for name, start_date, end_date in [
                ("started and ended in the period", period_start + day, period_start + 2 * day),
                ("ended at the period end", period_start - 10 * day, period_end),
                ("ended without a launch", None, period_start + 3 * day),
            ]
        ]


class TestPrecomputationSettings(BaseTest):
    def test_lists_the_teams_with_precomputation_enabled(self) -> None:
        enabled_team = Team.objects.create(organization=self.organization, name="Enabled")
        disabled_team = Team.objects.create(organization=self.organization, name="Disabled")
        unconfigured_team = Team.objects.create(organization=self.organization, name="Unconfigured")
        TeamExperimentsConfig.objects.create(team=self.team, experiment_precomputation_enabled=True)
        TeamExperimentsConfig.objects.create(team=enabled_team, experiment_precomputation_enabled=True)
        TeamExperimentsConfig.objects.create(team=disabled_team, experiment_precomputation_enabled=False)

        assert api.list_precomputation_enabled_team_ids() == {self.team.id, enabled_team.id}
        assert api.list_precomputation_enabled_team_ids([self.team.id, disabled_team.id, unconfigured_team.id]) == {
            self.team.id
        }

    @parameterized.expand([("turns_off_an_auto_enrollment", True, False), ("creates_the_missing_row", False, True)])
    def test_setting_precomputation_marks_it_as_a_manual_decision(
        self, _name: str, auto_enrolled: bool, enabled: bool
    ) -> None:
        if auto_enrolled:
            TeamExperimentsConfig.objects.create(
                team=self.team,
                experiment_precomputation_enabled=True,
                precomputation_enabled_set_by=TeamExperimentsConfig.PrecomputationEnabledSetBy.AUTO,
            )

        api.set_precomputation_enabled(team_id=self.team.id, enabled=enabled)

        config = TeamExperimentsConfig.objects.get(team=self.team)
        assert (config.experiment_precomputation_enabled, config.precomputation_enabled_set_by) == (
            enabled,
            TeamExperimentsConfig.PrecomputationEnabledSetBy.MANUAL,
        )


class TestTeamExperimentsSettings(BaseTest):
    def test_reads_every_setting(self) -> None:
        TeamExperimentsConfig.objects.create(
            team=self.team,
            experiment_recalculation_times=["02:00:00", "14:00:00"],
            default_experiment_confidence_level=Decimal("0.90"),
            default_experiment_stats_method="frequentist",
            experiment_precomputation_enabled=False,
            default_only_count_matured_users=True,
            default_cuped_enabled=False,
            default_cuped_lookback_days=14,
            default_minimum_detectable_effect=7,
            default_sequential_testing_enabled=True,
            default_sequential_tuning_parameter=5000,
            flag_cleanup_repository="posthog/posthog",
        )

        with self.assertNumQueries(1), capture_db_queries() as queries:
            settings = api.get_team_experiments_settings(self.team.id)

        # A team join must keep the deprecated taxonomy columns deferred, as `TeamManager` does.
        selected = " ".join(query["sql"] for query in queries.captured_queries)
        assert [attr for attr in DEPRECATED_ATTRS if f'"{attr}"' in selected] == []
        assert settings == TeamExperimentsSettings(
            experiment_recalculation_times=("02:00:00", "14:00:00"),
            default_experiment_confidence_level=Decimal("0.90"),
            default_experiment_stats_method="frequentist",
            experiment_precomputation_enabled=False,
            default_only_count_matured_users=True,
            default_cuped_enabled=False,
            default_cuped_lookback_days=14,
            default_minimum_detectable_effect=7,
            default_sequential_testing_enabled=True,
            default_sequential_tuning_parameter=5000,
            flag_cleanup_repository="posthog/posthog",
        )

    def test_update_changes_only_the_settings_it_sets(self) -> None:
        TeamExperimentsConfig.objects.create(
            team=self.team,
            experiment_recalculation_times=["02:00:00"],
            default_cuped_lookback_days=14,
            default_minimum_detectable_effect=7,
        )

        with patch(
            "products.tasks.backend.facade.repo_selection.team_repository_names",
            return_value={"posthog/posthog": "PostHog/posthog"},
        ):
            updated = api.update_team_experiments_settings(
                team_id=self.team.id,
                update=TeamExperimentsSettingsUpdate(
                    experiment_recalculation_times=("14:00:00", "02:00:00"),
                    default_experiment_confidence_level=Decimal("0.90"),
                    default_cuped_lookback_days=None,
                    flag_cleanup_repository="PostHog/PostHog",
                ),
            )

        stored = api.get_team_experiments_settings(self.team.id)
        assert updated == stored
        assert (
            stored.experiment_recalculation_times,
            stored.default_experiment_confidence_level,
            stored.default_cuped_lookback_days,
            stored.default_minimum_detectable_effect,
            stored.flag_cleanup_repository,
        ) == (("14:00:00", "02:00:00"), Decimal("0.90"), None, 7, "posthog/posthog")

    @parameterized.expand(
        [
            (
                "recalculation_times_too_close",
                {"experiment_recalculation_times": ("08:00:00", "09:00:00")},
                "experiment_recalculation_times",
                "Recalculation times must be at least 6 hours apart.",
            ),
            (
                "recalculation_times_empty",
                {"experiment_recalculation_times": ()},
                "experiment_recalculation_times",
                "Recalculation times must be a non-empty list of 'HH:00:00' strings.",
            ),
            (
                "confidence_level_of_one",
                {"default_experiment_confidence_level": Decimal("1.00")},
                "default_experiment_confidence_level",
                "Ensure this value is less than or equal to 0.99.",
            ),
            (
                "unknown_stats_method",
                {"default_experiment_stats_method": "magic"},
                "default_experiment_stats_method",
                "Value 'magic' is not a valid choice.",
            ),
            (
                "cuped_lookback_too_long",
                {"default_cuped_lookback_days": 31},
                "default_cuped_lookback_days",
                "Ensure this value is less than or equal to 30.",
            ),
            (
                "malformed_repository",
                {"flag_cleanup_repository": "not-a-repo"},
                "flag_cleanup_repository",
                "Repository must be in the format organization/repository",
            ),
            (
                "repository_outside_the_installation",
                {"flag_cleanup_repository": "other/repo"},
                "flag_cleanup_repository",
                "This repository is not connected to the project's GitHub integration.",
            ),
        ]
    )
    def test_update_refuses_an_invalid_setting_and_saves_nothing(
        self, _name: str, invalid: dict[str, Any], field: str, message: str
    ) -> None:
        before = api.get_team_experiments_settings(self.team.id)

        with (
            patch(
                "products.tasks.backend.facade.repo_selection.team_repository_names",
                return_value={"posthog/posthog": "PostHog/posthog"},
            ),
            pytest.raises(ExperimentValidationError) as raised,
        ):
            api.update_team_experiments_settings(
                team_id=self.team.id, update=TeamExperimentsSettingsUpdate(default_cuped_enabled=True, **invalid)
            )

        assert (raised.value.field, str(raised.value)) == (field, message)
        assert api.get_team_experiments_settings(self.team.id) == before
