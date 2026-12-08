from datetime import UTC, datetime, timedelta

from posthog.test.base import BaseTest, ClickhouseTestMixin

from posthog.constants import AvailableFeature
from posthog.models.event.util import bulk_create_events

from products.access_control.backend.models.access_control import AccessControl
from products.ai_observability.backend.facade.clustering import ClustersAccessDeniedError, get_latest_cluster_run
from products.ai_observability.backend.facade.clustering_contracts import (
    ClusterRunSummary,
    LatestClusterRun,
    LatestClusterRunStatus,
    TopCluster,
)
from products.ai_observability.backend.models.clustering_config import ClusteringConfig
from products.ai_observability.backend.models.clustering_job import ClusteringJob

from .logic.traces.rows import make_cluster, make_cluster_run_event


class TestGetLatestClusterRun(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        ClusteringConfig.objects.create(team=self.team, enabled=True)
        self.job = ClusteringJob.objects.create(team=self.team, name="Support traces", analysis_level="trace")

    def test_reads_the_newest_scheduled_run_of_a_traces_job_whatever_its_name(self) -> None:
        ran_at = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
        run_id = f"{self.team.pk}_trace_20261130_030000_{self.job.id}"
        bulk_create_events(
            [
                make_cluster_run_event(
                    uuid="00000000-0000-0000-0000-0000000c7301",
                    team=self.team,
                    timestamp=ran_at,
                    clusters=[make_cluster(-1, ["trace-3"]), make_cluster(4, ["trace-1"], title="Billing questions")],
                    run_id=run_id,
                    job_id=str(self.job.id),
                    job_name=self.job.name,
                )
            ]
        )

        assert get_latest_cluster_run(self.team, self.user) == LatestClusterRun(
            status=LatestClusterRunStatus.OK,
            run=ClusterRunSummary(
                id=run_id,
                job_name="Support traces",
                ran_at=ran_at,
                window_start=ran_at - timedelta(days=7),
                window_end=ran_at,
                window_days=7,
                items_analysed=2,
                clusters=[TopCluster(id=4, title="Billing questions", size=1, share=0.5)],
            ),
        )

    def test_a_project_set_up_without_runs_has_no_run(self) -> None:
        assert get_latest_cluster_run(self.team, self.user) == LatestClusterRun(
            status=LatestClusterRunStatus.NO_RUN, run=None
        )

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

        with self.assertRaises(ClustersAccessDeniedError):
            get_latest_cluster_run(self.team, self.user)
