from datetime import UTC, datetime, timedelta

from posthog.test.base import APIBaseTest, ClickhouseTestMixin

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models.event.util import bulk_create_events

from products.access_control.backend.models.access_control import AccessControl
from products.ai_observability.backend.models.clustering_config import ClusteringConfig
from products.ai_observability.backend.models.clustering_job import ClusteringJob

from ...logic.traces.rows import make_cluster, make_cluster_run_event


class TestClusterRunsLatestView(ClickhouseTestMixin, APIBaseTest):
    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/ai_observability/cluster_runs/latest/"

    def _set_up_clustering(self) -> ClusteringJob:
        ClusteringConfig.objects.create(team=self.team, enabled=True)
        return ClusteringJob.objects.create(team=self.team, name="Default - traces", analysis_level="trace")

    def test_serves_the_latest_run_in_camel_case(self) -> None:
        job = self._set_up_clustering()
        ran_at = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
        run_id = f"{self.team.pk}_trace_20261130_030000_{job.id}"
        bulk_create_events(
            [
                make_cluster_run_event(
                    uuid="00000000-0000-0000-0000-0000000c7401",
                    team=self.team,
                    timestamp=ran_at,
                    clusters=[make_cluster(4, ["trace-1", "trace-2"], title="Billing questions")],
                    run_id=run_id,
                    job_id=str(job.id),
                )
            ]
        )

        response = self.client.get(self._url())

        assert response.status_code == 200, response.content
        assert response.json() == {
            "status": "ok",
            "run": {
                "id": run_id,
                "jobName": "Default - traces",
                "ranAt": ran_at.isoformat().replace("+00:00", "Z"),
                "windowStart": (ran_at - timedelta(days=7)).isoformat().replace("+00:00", "Z"),
                "windowEnd": ran_at.isoformat().replace("+00:00", "Z"),
                "windowDays": 7,
                "itemsAnalysed": 2,
                "clusters": [{"id": 4, "title": "Billing questions", "size": 2, "share": 1.0}],
            },
        }

    @parameterized.expand([("not set up", False, "not_set_up"), ("set up without runs", True, "no_run")])
    def test_serves_why_there_is_no_run(self, _name: str, set_up: bool, status: str) -> None:
        if set_up:
            self._set_up_clustering()

        response = self.client.get(self._url())

        assert (response.status_code, response.json()) == (200, {"status": status, "run": None})

    def test_a_user_without_cluster_access_is_refused(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team,
            resource="ai_observability_clusters",
            access_level="none",
            organization_member=self.organization_membership,
        )

        assert self.client.get(self._url()).status_code == 403

    @parameterized.expand(
        [("the clusters scope", "ai_observability_clusters:read", 200), ("another scope", "llm_analytics:read", 403)]
    )
    def test_an_api_key_needs_the_clusters_scope(self, _name: str, scope: str, status: int) -> None:
        key = self.create_personal_api_key_with_scopes([scope])
        self.client.logout()

        response = self.client.get(self._url(), headers={"authorization": f"Bearer {key}"})

        assert response.status_code == status, response.content
