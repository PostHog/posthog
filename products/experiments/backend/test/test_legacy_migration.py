from contextlib import AbstractContextManager, nullcontext
from uuid import uuid4

from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.team.team import Team

from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.team_access_control_config import TeamAccessControlConfig
from products.experiments.backend.models.experiment import Experiment, ExperimentSavedMetric, ExperimentToSavedMetric
from products.feature_flags.backend.models.feature_flag import FeatureFlag

from ee.api.test.base import APILicensedTest

LEGACY_TRENDS_METRIC = {
    "kind": "ExperimentTrendsQuery",
    "count_query": {"series": [{"kind": "EventsNode", "event": "$pageview"}]},
}
LEGACY_FUNNEL_QUERY = {
    "kind": "ExperimentFunnelsQuery",
    "funnels_query": {"series": [{"kind": "EventsNode", "event": "signed_up", "name": "x"}]},
}


class TestExperimentMigrateEndpoint(APILicensedTest):
    def setUp(self) -> None:
        super().setUp()
        self.experiment = Experiment.objects.create(
            team=self.team,
            name="Legacy experiment",
            created_by=self.user,
            feature_flag=FeatureFlag.objects.create(team=self.team, key="legacy-flag", created_by=self.user),
            metrics=[LEGACY_TRENDS_METRIC],
        )
        self.shared_metric = ExperimentSavedMetric.objects.create(
            team=self.team,
            name="Legacy shared metric",
            created_by=self.user,
            query=LEGACY_FUNNEL_QUERY,
        )
        ExperimentToSavedMetric.objects.create(
            experiment=self.experiment, saved_metric=self.shared_metric, metadata={"type": "secondary"}
        )

    def _migrate(self):
        return self.client.post(f"/api/projects/{self.team.id}/experiments/{self.experiment.id}/migrate")

    def test_migrates_the_experiment_and_its_legacy_shared_metric(self) -> None:
        response = self._migrate()
        assert response.status_code == status.HTTP_200_OK, response.json()

        migrated = Experiment.objects.get(pk=response.json()["id"])
        assert migrated.id != self.experiment.id
        assert migrated.metrics is not None
        [migrated_metric] = migrated.metrics
        assert migrated_metric["kind"] == "ExperimentMetric"
        assert migrated_metric["metric_type"] == "mean"
        assert migrated_metric["source"] == {"kind": "EventsNode", "event": "$pageview"}
        assert migrated.feature_flag_id == self.experiment.feature_flag_id

        self.experiment.refresh_from_db()
        assert self.experiment.stats_config is not None
        assert migrated.stats_config is not None
        assert self.experiment.stats_config["migrated_to"] == migrated.id
        assert migrated.stats_config["migrated_from"] == self.experiment.id

        link = ExperimentToSavedMetric.objects.get(experiment=migrated)
        assert link.metadata == {"type": "secondary"}
        assert link.saved_metric_id != self.shared_metric.id
        assert link.saved_metric.query["kind"] == "ExperimentMetric"

        self.shared_metric.refresh_from_db()
        assert self.shared_metric.metadata is not None
        assert self.shared_metric.metadata["migrated_to"] == link.saved_metric_id

    def test_copies_keep_the_object_access_rules_of_their_sources(self) -> None:
        environment = Team.objects.create(
            organization=self.organization, project=self.team.project, parent_team=self.team, name="Staging"
        )
        AccessControl.objects.create(
            team=self.team, resource="experiment", resource_id=str(self.experiment.id), access_level="none"
        )
        AccessControl.objects.create(
            team=environment, resource="experiment", resource_id=str(self.experiment.id), access_level="viewer"
        )
        AccessControl.objects.create(
            team=self.team,
            resource="experiment_saved_metric",
            resource_id=str(self.shared_metric.id),
            access_level="none",
        )

        response = self._migrate()
        assert response.status_code == status.HTTP_200_OK, response.json()

        migrated_id = response.json()["id"]
        migrated_metric_id = ExperimentToSavedMetric.objects.get(experiment_id=migrated_id).saved_metric_id
        copied_rules = set(
            AccessControl.objects.filter(team=self.team).values_list("resource", "resource_id", "access_level")
        )
        assert ("experiment", str(migrated_id), "none") in copied_rules
        assert ("experiment_saved_metric", str(migrated_metric_id), "none") in copied_rules
        assert AccessControl.objects.filter(
            team=environment, resource="experiment", resource_id=str(migrated_id), access_level="viewer"
        ).exists()

    @parameterized.expand(["terraform_lock", "rule_cap"])
    def test_refuses_a_copy_that_cannot_get_the_access_rules_of_its_source(self, cause: str) -> None:
        AccessControl.objects.create(
            team=self.team, resource="experiment", resource_id=str(self.experiment.id), access_level="none"
        )
        context: AbstractContextManager = nullcontext()
        if cause == "terraform_lock":
            TeamAccessControlConfig.objects.create(team=self.team, is_managed_by_terraform=True)
        else:
            context = patch("products.access_control.backend.facade.api.ACCESS_CONTROL_MAX_OBJECTS_PER_RESOURCE", 1)

        with context:
            response = self._migrate()

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not Experiment.objects.filter(stats_config__migrated_from=self.experiment.id).exists()
        assert not ExperimentSavedMetric.objects.filter(metadata__migrated_from=self.shared_metric.id).exists()

    def test_refuses_to_link_an_earlier_shared_metric_copy_the_user_cannot_view(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        second = Experiment.objects.create(
            team=self.team,
            name="Second legacy experiment",
            created_by=self.user,
            feature_flag=FeatureFlag.objects.create(team=self.team, key="second-legacy-flag", created_by=self.user),
            metrics=[LEGACY_TRENDS_METRIC],
        )
        ExperimentToSavedMetric.objects.create(experiment=second, saved_metric=self.shared_metric, metadata={})
        metric_copy_id = ExperimentToSavedMetric.objects.get(experiment_id=self._migrate().json()["id"]).saved_metric_id
        AccessControl.objects.create(
            team=self.team, resource="experiment_saved_metric", resource_id=str(metric_copy_id), access_level="none"
        )
        self.client.force_login(self._create_user("member@posthog.com"))

        response = self.client.post(f"/api/projects/{self.team.id}/experiments/{second.id}/migrate")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not Experiment.objects.filter(stats_config__migrated_from=second.id).exists()

    def test_refuses_an_earlier_copy_the_user_cannot_view(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        copy_id = self._migrate().json()["id"]
        AccessControl.objects.create(
            team=self.team, resource="experiment", resource_id=str(copy_id), access_level="none"
        )
        self.client.force_login(self._create_user("member@posthog.com"))

        response = self._migrate()

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_migrated_metrics_get_uuids_and_fingerprints(self) -> None:
        migrated = Experiment.objects.get(pk=self._migrate().json()["id"])

        assert migrated.metrics is not None
        assert migrated.metrics[0]["uuid"]
        assert migrated.metrics[0]["fingerprint"]
        # No ordering is written: the results page renders stored order until someone reorders.
        assert migrated.primary_metrics_ordered_uuids is None
        assert migrated.secondary_metrics_ordered_uuids is None

    def test_the_copy_starts_unlinked_from_the_source_flag_rule(self) -> None:
        rule_id = uuid4()
        Experiment.objects.filter(pk=self.experiment.pk).update(
            feature_flag_rule_id=rule_id, feature_flag_rule_snapshot={"variants": []}
        )

        migrated = Experiment.objects.get(pk=self._migrate().json()["id"])

        assert migrated.feature_flag_rule_id is None
        assert migrated.feature_flag_rule_snapshot is None

    def test_migrates_again_when_the_earlier_copy_was_deleted(self) -> None:
        first = Experiment.objects.get(pk=self._migrate().json()["id"])
        first_id = first.id
        ExperimentSavedMetric.objects.get(
            pk=ExperimentToSavedMetric.objects.get(experiment=first).saved_metric_id
        ).delete()
        first.delete()

        response = self._migrate()

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["id"] != first_id
        second = Experiment.objects.get(pk=response.json()["id"])
        assert ExperimentToSavedMetric.objects.get(experiment=second).saved_metric.query["kind"] == "ExperimentMetric"

    def test_migrating_twice_returns_the_first_copy(self) -> None:
        first = self._migrate().json()["id"]
        second = self._migrate()

        assert second.status_code == status.HTTP_200_OK
        assert second.json()["id"] == first
        assert Experiment.objects.filter(team=self.team).count() == 2
        assert ExperimentSavedMetric.objects.filter(team=self.team).count() == 2

    def test_names_the_shared_metric_that_converts_to_an_invalid_metric(self) -> None:
        ExperimentSavedMetric.objects.filter(pk=self.shared_metric.pk).update(
            query={"kind": "ExperimentFunnelsQuery", "funnels_query": {"series": []}}
        )

        response = self._migrate()

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            "Couldn't migrate this experiment: "
            f'The shared metric "Legacy shared metric" (id {self.shared_metric.id}) is not valid: '
            "funnel metrics require at least one step. "
            "The experiment exposure event is added as the initial step automatically. "
            "Contact support if it keeps happening."
        )
        assert Experiment.objects.filter(team=self.team).count() == 1
        assert ExperimentSavedMetric.objects.filter(team=self.team).count() == 1

    @parameterized.expand(
        [
            ("duplicate", "Duplication is not supported for experiments using legacy metrics."),
            ("copy_to_project", "Copying is not supported for experiments using legacy metrics."),
        ]
    )
    def test_refuses_to_copy_a_legacy_experiment_before_reading_the_request(self, action: str, detail: str) -> None:
        response = self.client.post(f"/api/projects/{self.team.id}/experiments/{self.experiment.id}/{action}", {})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"detail": detail}
        assert Experiment.objects.filter(team=self.team).count() == 1

    def test_rejects_an_experiment_that_is_already_on_the_new_engine(self) -> None:
        Experiment.objects.filter(pk=self.experiment.pk).update(metrics=[])
        ExperimentToSavedMetric.objects.filter(experiment=self.experiment).delete()

        response = self._migrate()

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert Experiment.objects.filter(team=self.team).count() == 1
