from datetime import date
from uuid import UUID

from posthog.test.base import BaseTest
from unittest import TestCase
from unittest.mock import Mock, patch

from django.test import override_settings

import numpy as np

from products.ai_observability.backend.logic.clustering.generation_trends import describe_groups, match_groups
from products.ai_observability.backend.logic.clustering.trend_config import enabled_jobs
from products.ai_observability.backend.logic.clustering.trend_run import TrendItem, snapshot_clusters
from products.ai_observability.backend.models import (
    ClusteringConfig,
    ClusteringJob,
    GenerationTrend,
    GenerationTrendDay,
)
from products.ai_observability.backend.temporal.generation_trends import (
    _checkpoint_labels,
    plan_trend_days,
    process_trend_day,
)


class TestGenerationTrends(TestCase):
    def test_native_rows_use_the_finalized_group_and_keep_noise_out_of_its_members(self):
        items = [
            TrendItem(
                id=key,
                embedding=v,
                timestamp="2026-01-02T12:00:00Z",
                trace_id=f"trace-{key}",
            )
            for key, v in [("a", [1.0, 0.0]), ("b", [0.9, 0.1]), ("c", [0.0, 1.0])]
        ]
        group, noise = snapshot_clusters(
            items, {"stable": ["a", "b"], "unassigned": ["c"]}, [{"id": "stable"}], "generation"
        )
        self.assertEqual((group["trend_id"], group["size"], set(group["traces"])), ("stable", 2, {"a", "b"}))
        self.assertEqual(group["traces"]["a"]["trace_id"], "trace-a")
        self.assertEqual(group["traces"]["a"]["generation_id"], "a")
        self.assertEqual((noise["trend_id"], noise["cluster_id"], set(noise["traces"])), (None, -1, {"c"}))

    def test_two_local_groups_can_continue_one_trend_and_noise_stays_unassigned(self):
        vectors = np.asarray([[1, 0], [0.99, 0.01], [0, 1], [-1, 0]])
        groups = describe_groups(["a", "b", "c", "d"], vectors, np.array([0, 1, 2, -1]))
        self.assertEqual(match_groups({3: np.array([1, 0])}, groups, "2026-01-02", next_number=9), [3, 3, 9])
        self.assertEqual([group.members for group in groups], [["a"], ["b"], ["c"]])

    def test_retired_numbers_are_not_reused(self):
        groups = describe_groups(["a"], np.array([[1, 0]]), np.array([0]))
        self.assertEqual(match_groups({}, groups, "2026-01-02", next_number=6), [6])

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("products.ai_observability.backend.logic.clustering.trend_config.posthoganalytics.get_feature_flag_result")
    def test_flag_limits_work_to_the_selected_region_project_and_job(self, flag):
        job = UUID(int=1)
        flag.return_value.payload = {"EU": {"1": [str(job)]}, "US": {"2": [str(job), "invalid"], "3": False}}
        flag.return_value.enabled = True
        self.assertEqual(enabled_jobs(), {(2, job)})
        flag.return_value.enabled = False
        self.assertEqual(enabled_jobs(), set())


class TestDailyTrendLabels(BaseTest):
    @patch("products.ai_observability.backend.temporal.generation_trends.enabled_jobs")
    def test_first_day_is_retried_before_the_backfill_advances(self, targets):
        job = ClusteringJob.objects.create(team=self.team, name="Bookings", analysis_level="trace")
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        ClusteringConfig.objects.update_or_create(team=self.team, defaults={"enabled": True})
        targets.return_value = {(self.team.id, job.id)}
        first = plan_trend_days("2026-01-15T07:00:00+00:00")[0]
        with self.assertRaisesRegex(RuntimeError, "sampling failed"):
            process_trend_day(first, Mock(side_effect=RuntimeError("sampling failed")), Mock(), Mock())
        retry = plan_trend_days("2026-01-16T07:00:00+00:00")[0]
        self.assertEqual(retry.day, date(2026, 1, 1))
        process_trend_day(retry, Mock(return_value=([], [])), Mock(return_value={}), Mock())
        self.assertEqual(plan_trend_days("2026-01-16T07:00:00+00:00")[0].day, date(2026, 1, 2))

    def test_delivery_retry_preserves_the_same_cluster_label_in_history_and_the_run(self):
        job = ClusteringJob.objects.create(team=self.team, name="Bookings", analysis_level="trace")
        group = GenerationTrend.objects.for_team(self.team.id).create(
            team=self.team, job=job, scope="scope", number=0, title="", vector_date=date(2026, 1, 2)
        )
        snapshot = GenerationTrendDay.objects.for_team(self.team.id).create(
            team=self.team,
            job=job,
            scope=group.scope,
            day=date(2026, 1, 2),
            sampled=12,
            unassigned=0,
            groups=[{"id": str(group.id), "count": 12, "examples": []}],
            pending_membership={
                "clusters": [{"cluster_id": 0, "trend_id": str(group.id)}],
                "batch_run_ids": {"a": "batch"},
            },
        )
        label = {"title": "Booking changes", "description": "- Changes to upcoming bookings\n- Date and time requests"}
        _checkpoint_labels(snapshot, {0: label})
        saved = _checkpoint_labels(snapshot, {0: {"title": "A second response", "description": "Different wording"}})
        self.assertEqual(saved.groups[0]["title"], label["title"])
        self.assertEqual(saved.groups[0]["description"], label["description"])
        assert saved.pending_membership is not None
        self.assertEqual(saved.pending_membership["clusters"][0]["description"], label["description"])
        group.refresh_from_db()
        self.assertEqual(group.title, label["title"])
