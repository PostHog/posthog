import uuid
from datetime import date, timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from products.ai_observability.backend.logic.clustering.scope import scope_key
from products.ai_observability.backend.logic.clustering.trend_config import history_scope
from products.ai_observability.backend.models import ClusteringConfig, ClusteringJob, ClusterTrendDay


class TestClusterTrends(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.url = f"/api/environments/{self.team.id}/ai_observability/cluster_trends/"
        self.config_url = f"/api/environments/{self.team.id}/llm_analytics/clustering_config/"
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        ClusteringConfig.objects.update_or_create(team=self.team, defaults={"enabled": True})

    @parameterized.expand([("ai_observability_clusters:read", 200), ("llm_analytics:read", 403)])
    def test_history_requires_the_clusters_read_scope(self, scope, expected):
        key = self.create_personal_api_key_with_scopes([scope])
        self.client.logout()
        response = self.client.get(self.url, headers={"authorization": f"Bearer {key}"})
        assert response.status_code == expected

    @parameterized.expand([("trace",), ("generation",)])
    @patch("products.ai_observability.backend.facade.clustering.enabled_jobs")
    def test_trend_history_includes_only_finalized_days_in_the_current_job_scope(self, level, targets):
        job = ClusteringJob.objects.create(team=self.team, name="Support", analysis_level=level)
        scope = history_scope(scope_key(level, []))
        for day, version, pending in [(1, scope, None), (2, scope, {"awaiting_sample": True}), (3, "old", None)]:
            ClusterTrendDay.objects.for_team(self.team.id).create(
                team=self.team,
                job=job,
                scope=version,
                day=date(2026, 1, day),
                sampled=5,
                unassigned=5,
                pending_membership=pending,
            )
        targets.return_value = {(self.team.id, job.id)}
        assert self.client.get(self.config_url).json()["trends_enabled"] is True
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([(day["day"], day["clustered"]) for day in response.json()["days"]], [("2026-01-01", False)])
        self.assertEqual(response.json()["days"][0]["analysisLevel"], level)
        self.assertEqual(
            response.json()["days"][0]["runId"],
            f"{self.team.id}_{level}_20260101_000000_{job.id}_{scope}_daily",
        )
        targets.return_value = {(self.team.id + 1, job.id)}
        assert self.client.get(self.config_url).json()["trends_enabled"] is False
        self.assertEqual(self.client.get(self.url).json(), {"days": []})

    @patch("products.ai_observability.backend.facade.clustering.enabled_jobs")
    def test_group_first_seen_predates_the_visible_history(self, targets):
        job = ClusteringJob.objects.create(team=self.team, name="Support", analysis_level="generation")
        targets.return_value = {(self.team.id, job.id)}
        start = date(2026, 1, 1)
        group = {"id": str(uuid.uuid4()), "title": "Test group", "first_seen": start.isoformat(), "count": 2}
        ClusterTrendDay.objects.for_team(self.team.id).bulk_create(
            [
                ClusterTrendDay(
                    team=self.team,
                    job=job,
                    scope=history_scope(scope_key("generation", [])),
                    day=start + timedelta(days=i),
                    sampled=4 if i == 3 else 10,
                    unassigned=4 if i == 3 else (8 if i in (0, 2, 33) else 10),
                    groups=[group] if i in (0, 2, 33) else [],
                )
                for i in range(34)
            ]
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["days"]), 30)
        self.assertEqual(response.json()["days"][-1]["previousDay"], "2026-01-03")
        self.assertEqual(response.json()["days"][0]["groups"][0]["firstSeen"], start.isoformat())
