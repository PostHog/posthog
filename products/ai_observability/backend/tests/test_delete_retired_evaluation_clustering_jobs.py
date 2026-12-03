from posthog.test.base import BaseTest

from django.core.management import call_command

from products.ai_observability.backend.models.clustering_job import ClusteringJob


class TestDeleteRetiredEvaluationClusteringJobs(BaseTest):
    def test_cleanup_releases_retired_names_and_preserves_supported_jobs_on_retry(self):
        jobs = ClusteringJob.objects.filter(team=self.team)
        ClusteringJob.objects.bulk_create(
            [
                ClusteringJob(team=self.team, name="Active", analysis_level="trace"),
                ClusteringJob(team=self.team, name="Disabled", analysis_level="generation", enabled=False),
                ClusteringJob(team=self.team, name="Reusable", analysis_level="evaluation"),
                ClusteringJob(team=self.team, name="Also reusable", analysis_level="evaluation", enabled=False),
            ]
        )
        call_command("delete_retired_evaluation_clustering_jobs", dry_run=True)
        assert jobs.filter(analysis_level="evaluation").count() == 2

        call_command("delete_retired_evaluation_clustering_jobs", batch_size=1)
        ClusteringJob.objects.create(team=self.team, name="Reusable", analysis_level="generation")
        call_command("delete_retired_evaluation_clustering_jobs", batch_size=1)

        assert set(jobs.values_list("name", "analysis_level")) == {
            ("Active", "trace"),
            ("Disabled", "generation"),
            ("Reusable", "generation"),
        }
