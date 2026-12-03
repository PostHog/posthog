import re
from datetime import UTC, datetime, timedelta

from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import patch

from posthog.models.event.util import bulk_create_events

from products.ai_observability.backend.logic.clustering.eligibility_queries import (
    _skip_list_cache,
    eligible_clustering_team_ids,
)
from products.ai_observability.backend.logic.clustering.latest_run import DEFAULT_TRACES_JOB, newest_scheduled_run
from products.ai_observability.backend.logic.clustering.latest_run_queries import (
    ClusteringJobRow,
    JobRunRow,
    RunClusterRow,
    load_clustering_setup,
    load_job_runs,
    load_run_clusters,
)
from products.ai_observability.backend.models.clustering_config import ClusteringConfig
from products.ai_observability.backend.models.clustering_job import ClusteringJob

from ..traces.rows import make_cluster, make_cluster_run_event

JOB = "0192f2a4-5c1e-7000-8000-0000000c7a01"
OTHER_JOB = "0192f2a4-5c1e-7000-8000-0000000c7a02"
SCHEDULED = "00000000-0000-0000-0000-0000000c7101"
MANUAL = "00000000-0000-0000-0000-0000000c7102"
OTHER_JOBS = "00000000-0000-0000-0000-0000000c7103"


class TestLoadClusteringSetup(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        _skip_list_cache.clear()
        self.addCleanup(_skip_list_cache.clear)

    def test_reads_whether_the_scheduler_runs_the_project_and_its_default_traces_job(self) -> None:
        ClusteringConfig.objects.create(team=self.team, enabled=True)
        ClusteringJob.objects.create(team=self.team, name="Support traces", analysis_level="trace")
        job = ClusteringJob.objects.create(
            team=self.team, name=DEFAULT_TRACES_JOB.name, analysis_level="trace", enabled=False
        )

        setup = load_clustering_setup(self.team, DEFAULT_TRACES_JOB)

        assert (setup.project_eligible, setup.job) == (
            True,
            ClusteringJobRow(id=str(job.id), name=DEFAULT_TRACES_JOB.name, enabled=False),
        )

    def test_a_project_without_approved_ai_data_processing_is_not_eligible(self) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        ClusteringConfig.objects.create(team=self.team, enabled=True)

        setup = load_clustering_setup(self.team, DEFAULT_TRACES_JOB)

        assert setup.project_eligible is False

    def test_the_scheduler_skip_list_drops_a_project_from_the_scheduler_only_and_the_setup_never_reads_the_flag(
        self,
    ) -> None:
        ClusteringConfig.objects.create(team=self.team, enabled=True)

        with patch("posthoganalytics.get_feature_flag_payload", return_value={"skip_team_ids": [self.team.pk]}) as flag:
            setup = load_clustering_setup(self.team, DEFAULT_TRACES_JOB)
            flag_reads_for_setup = flag.call_count
            scheduled = eligible_clustering_team_ids([self.team.pk])

        assert (setup.project_eligible, flag_reads_for_setup, scheduled) == (True, 0, set())

    def test_the_default_name_at_another_level_is_not_the_default_traces_job(self) -> None:
        ClusteringJob.objects.create(team=self.team, name=DEFAULT_TRACES_JOB.name, analysis_level="generation")

        setup = load_clustering_setup(self.team, DEFAULT_TRACES_JOB)

        assert (setup.project_eligible, setup.job) == (False, None)


class TestLoadJobRuns(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.now = datetime.now(UTC).replace(microsecond=0)

    def _run(self, uuid: str, days_ago: float, run_id: str, job_id: str = JOB) -> dict[str, object]:
        return make_cluster_run_event(
            uuid=uuid,
            team=self.team,
            timestamp=self.now - timedelta(days=days_ago),
            clusters=[make_cluster(0, ["trace-1", "trace-2"])],
            run_id=run_id,
            job_id=job_id,
            job_name="Default - traces",
        )

    def test_reads_the_newest_scheduled_run_of_the_job(self) -> None:
        bulk_create_events(
            [
                self._run(SCHEDULED, 2, f"1_trace_20260902_030000_{JOB}"),
                self._run(MANUAL, 1, f"1_trace_20260903_030000_{JOB}_adhoc"),
                self._run(OTHER_JOBS, 0.5, f"1_trace_20260903_150000_{OTHER_JOB}", job_id=OTHER_JOB),
            ]
        )

        rows = load_job_runs(self.team, None, JOB)

        assert sorted(row.uuid for row in rows) == [SCHEDULED, MANUAL]
        ran_at = self.now - timedelta(days=2)
        assert next(row for row in rows if row.uuid == SCHEDULED) == JobRunRow(
            uuid=SCHEDULED,
            ran_at=ran_at,
            run_id=f"1_trace_20260902_030000_{JOB}",
            job_id=JOB,
            window_start=ran_at - timedelta(days=7),
            window_end=ran_at,
            items_analysed=2,
        )
        newest = newest_scheduled_run(rows)
        assert newest is not None and newest.uuid == SCHEDULED

    def test_lookback_is_ninety_days(self) -> None:
        inside = "00000000-0000-0000-0000-0000000c7201"
        outside = "00000000-0000-0000-0000-0000000c7202"
        bulk_create_events(
            [
                self._run(inside, 89, f"1_trace_20260902_030000_{JOB}"),
                self._run(outside, 91, f"1_trace_20260901_030000_{JOB}"),
            ]
        )

        assert [row.uuid for row in load_job_runs(self.team, None, JOB)] == [inside]


class TestLoadRunClusters(ClickhouseTestMixin, BaseTest):
    def test_reads_only_cluster_id_title_and_size(self) -> None:
        ran_at = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
        bulk_create_events(
            [
                make_cluster_run_event(
                    uuid=SCHEDULED,
                    team=self.team,
                    timestamp=ran_at,
                    clusters=[
                        make_cluster(-1, ["trace-9"], title="Outliers"),
                        make_cluster(2, ["trace-1", "trace-2"], title="Billing questions"),
                    ],
                    job_id=JOB,
                ),
                make_cluster_run_event(
                    uuid=MANUAL,
                    team=self.team,
                    timestamp=ran_at,
                    clusters=[make_cluster(5, ["trace-3"], title="Password resets")],
                    job_id=JOB,
                ),
            ]
        )

        with self.capture_select_queries() as queries:
            clusters = load_run_clusters(self.team, None, event_uuid=SCHEDULED, ran_at=ran_at)

        assert clusters == (
            RunClusterRow(cluster_id=-1, title="Outliers", size=1),
            RunClusterRow(cluster_id=2, title="Billing questions", size=2),
        )
        [sql] = [query for query in queries if "$ai_trace_clusters" in query]
        assert re.search(r"SELECT\s+JSONExtract\(", sql), sql
        assert "Array(Tuple(cluster_id Int64, title String, size Int64))" in sql
