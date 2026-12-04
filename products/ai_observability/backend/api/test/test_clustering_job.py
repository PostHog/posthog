import uuid
from datetime import date, timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from products.ai_observability.backend.api.clustering_job import ClusteringJobSerializer
from products.ai_observability.backend.logic.clustering.scope import scope_key
from products.ai_observability.backend.logic.clustering.trend_config import history_scope
from products.ai_observability.backend.models import ClusteringConfig, GenerationTrendDay
from products.ai_observability.backend.models.clustering_job import ClusteringJob


class TestClusteringJobViewSet(APIBaseTest):
    def setUp(self):
        super().setUp()
        # Team creation auto-seeds three "Default - <level>" rows via the post_save
        # signal on Team (see models/clustering_job.py). Clear them so each test
        # starts from a clean slate — tests that specifically exercise the default
        # behavior recreate the rows they need.
        ClusteringJob.objects.filter(team=self.team).delete()

    def _url(self, suffix: str = "") -> str:
        base = f"/api/environments/{self.team.id}/llm_analytics/clustering_jobs/"
        return f"{base}{suffix}" if suffix else base

    def _create_job(self, **kwargs) -> ClusteringJob:
        defaults = {
            "team": self.team,
            "name": "Test Job",
            "analysis_level": "trace",
            "event_filters": [],
            "enabled": True,
        }
        defaults.update(kwargs)
        return ClusteringJob.objects.create(**defaults)

    def test_unauthenticated_user_cannot_access(self):
        self.client.logout()
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @parameterized.expand([("trace",), ("generation",)])
    @patch("products.ai_observability.backend.api.clustering_job.enabled_jobs")
    def test_trend_history_includes_only_finalized_days_in_the_current_job_scope(self, level, targets):
        job = self._create_job(analysis_level=level)
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        ClusteringConfig.objects.update_or_create(team=self.team, defaults={"enabled": True})
        scope = history_scope(scope_key(level, []))
        for day, version, pending in [(1, scope, None), (2, scope, {"awaiting_sample": True}), (3, "old", None)]:
            GenerationTrendDay.objects.for_team(self.team.id).create(
                team=self.team,
                job=job,
                scope=version,
                day=date(2026, 1, day),
                sampled=5,
                unassigned=5,
                pending_membership=pending,
            )
        targets.return_value = {(self.team.id, job.id)}
        response = self.client.get(self._url("trend_history/"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([(day["day"], day["clustered"]) for day in response.json()], [("2026-01-01", False)])
        self.assertEqual(response.json()[0]["analysis_level"], level)
        self.assertEqual(
            response.json()[0]["run_id"],
            f"{self.team.id}_{level}_20260101_000000_{job.id}_{scope_key(level, [])}_daily",
        )
        targets.return_value = {(self.team.id + 1, job.id)}
        self.assertEqual(self.client.get(self._url("trend_history/")).json(), [])

    def test_list_returns_empty_when_no_jobs(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], [])

    @patch("products.ai_observability.backend.api.clustering_job.enabled_jobs")
    def test_group_first_seen_predates_the_visible_history(self, targets):
        job = self._create_job(analysis_level="generation")
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        ClusteringConfig.objects.update_or_create(team=self.team, defaults={"enabled": True})
        targets.return_value = {(self.team.id, job.id)}
        start = date(2026, 1, 1)
        group = {"id": str(uuid.uuid4()), "title": "Test group", "examples": [], "count": 2}
        GenerationTrendDay.objects.for_team(self.team.id).bulk_create(
            [
                GenerationTrendDay(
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
        response = self.client.get(self._url("trend_history/"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 31)
        self.assertEqual([d["day"] for d in response.json() if d["baseline_only"]], ["2026-01-03"])
        self.assertEqual(response.json()[0]["groups"][0]["first_seen"], start.isoformat())

    def test_list_returns_supported_jobs_ordered_by_created_at(self):
        self._create_job(name="First")
        self._create_job(name="Default - evaluations", analysis_level="evaluation")
        self._create_job(name="Second", analysis_level="generation")
        response = self.client.get(self._url())
        names = [j["name"] for j in response.json()["results"]]
        self.assertEqual(names, ["First", "Second"])

    def test_create_job(self) -> None:
        response = self.client.post(
            self._url(),
            {"name": "Prod Traffic", "analysis_level": "trace", "event_filters": [], "enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["name"], "Prod Traffic")
        self.assertEqual(ClusteringJob.objects.filter(team=self.team).count(), 1)

    # The default test client uses force_login, which skips the scope check, so these
    # cases use a real Personal API Key — the path MCP and OAuth callers take — to lock
    # the scope the MCP tools must declare (ai_observability_clusters, not llm_analytics).
    @parameterized.expand(
        [
            ("correct_read_scope", ["ai_observability_clusters:read"], status.HTTP_200_OK),
            ("write_scope_grants_read", ["ai_observability_clusters:write"], status.HTTP_200_OK),
            ("wrong_scope_denied", ["llm_analytics:read"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_list_pak_scope(self, _name: str, scopes: list[str], expected_status: int) -> None:
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, expected_status)

    @parameterized.expand(
        [
            ("correct_write_scope", ["ai_observability_clusters:write"], status.HTTP_201_CREATED),
            ("read_scope_denied", ["ai_observability_clusters:read"], status.HTTP_403_FORBIDDEN),
            ("wrong_scope_denied", ["llm_analytics:write"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_create_pak_scope(self, _name: str, scopes: list[str], expected_status: int) -> None:
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")
        response = self.client.post(
            self._url(),
            {"name": "Scoped", "analysis_level": "trace", "event_filters": [], "enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, expected_status)

    @parameterized.expand([("model", "gpt-4"), ("null_value", None)])
    def test_create_job_with_filters(self, _name, value):
        filters = [{"key": "$ai_model", "value": value, "label": None, "operator": "exact", "type": "event"}]
        response = self.client.post(
            self._url(),
            {"name": "GPT-4 Only", "analysis_level": "generation", "event_filters": filters, "enabled": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        job = ClusteringJob.objects.get(id=response.json()["id"])
        self.assertEqual(job.event_filters, filters)
        self.assertEqual(job.analysis_level, "generation")

    def test_create_enforces_max_jobs_per_team(self):
        from products.ai_observability.backend.logic.clustering.constants import MAX_JOBS_PER_TEAM

        self._create_job(name="Default - evaluations", analysis_level="evaluation")
        for i in range(MAX_JOBS_PER_TEAM - 1):
            self._create_job(name=f"Job {i}")

        response = self.client.post(
            self._url(),
            {"name": "Last Available Slot", "analysis_level": "generation"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        response = self.client.post(
            self._url(),
            {"name": "Too Many", "analysis_level": "trace"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Maximum", response.json()["detail"])

    def test_create_enforces_unique_name_per_team(self):
        self._create_job(name="Duplicate", analysis_level="generation")
        response = self.client.post(
            self._url(),
            {"name": "Duplicate", "analysis_level": "trace"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already exists", response.json()["detail"])

    def test_partial_update(self):
        job = self._create_job(name="Old Name")
        response = self.client.patch(
            self._url(f"{job.id}/"),
            {"name": "New Name"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        job.refresh_from_db()
        self.assertEqual(job.name, "New Name")

    def test_update_enabled_toggle(self):
        job = self._create_job(enabled=True)
        response = self.client.patch(
            self._url(f"{job.id}/"),
            {"enabled": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        job.refresh_from_db()
        self.assertFalse(job.enabled)

    def test_destroy(self):
        job = self._create_job()
        response = self.client.delete(self._url(f"{job.id}/"))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(ClusteringJob.objects.filter(team=self.team).count(), 0)

    def test_cannot_see_other_teams_jobs(self):
        from posthog.models import Organization, Project, Team

        other_org = Organization.objects.create(name="other")
        other_project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=other_org)
        other_team = Team.objects.create(id=other_project.id, project=other_project, organization=other_org)
        ClusteringJob.objects.create(team=other_team, name="Other Team Job", analysis_level="trace")

        response = self.client.get(self._url())
        self.assertEqual(response.json()["results"], [])

    @parameterized.expand(
        [
            ("trace",),
            ("generation",),
        ]
    )
    def test_create_with_analysis_level(self, level):
        response = self.client.post(
            self._url(),
            {"name": f"Test {level}", "analysis_level": level},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["analysis_level"], level)

    @parameterized.expand([("invalid",), ("evaluation",)])
    def test_create_rejects_invalid_analysis_level(self, level):
        response = self.client.post(
            self._url(),
            {"name": "Bad Level", "analysis_level": level},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_disables_default_job_at_same_level(self):
        default_trace = self._create_job(name="Default - traces", analysis_level="trace", enabled=True)
        default_gen = self._create_job(name="Default - generations", analysis_level="generation", enabled=True)

        response = self.client.post(
            self._url(),
            {"name": "Prod Traffic", "analysis_level": "trace"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        default_trace.refresh_from_db()
        default_gen.refresh_from_db()
        self.assertFalse(default_trace.enabled)
        self.assertTrue(default_gen.enabled)

    def test_update_enforces_unique_name_per_team(self):
        self._create_job(name="Existing Name")
        job = self._create_job(name="Original")
        response = self.client.patch(
            self._url(f"{job.id}/"),
            {"name": "Existing Name"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already exists", response.json()["detail"])

    def test_update_allows_keeping_same_name(self):
        job = self._create_job(name="Keep Me")
        response = self.client.patch(
            self._url(f"{job.id}/"),
            {"name": "Keep Me", "enabled": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_create_does_not_disable_non_default_jobs(self):
        custom = self._create_job(name="Custom Trace Job", analysis_level="trace", enabled=True)

        response = self.client.post(
            self._url(),
            {"name": "Another Trace Job", "analysis_level": "trace"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        custom.refresh_from_db()
        self.assertTrue(custom.enabled)

    def _cohort_filter(self, cohort_id: int | str) -> dict:
        return {"key": "id", "value": cohort_id, "type": "cohort"}

    def test_create_with_valid_cohort_filter(self):
        from products.cohorts.backend.models.cohort import Cohort

        cohort = Cohort.objects.create(team=self.team, name="VIPs")
        response = self.client.post(
            self._url(),
            {
                "name": "VIP Traffic",
                "analysis_level": "trace",
                "event_filters": [self._cohort_filter(cohort.id)],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @parameterized.expand(
        [
            ("missing", 999_999),
            ("string_id_missing", "999999"),
        ]
    )
    def test_create_rejects_missing_cohort_filter(self, _name, cohort_id):
        response = self.client.post(
            self._url(),
            {
                "name": "Bad Cohort",
                "analysis_level": "trace",
                "event_filters": [self._cohort_filter(cohort_id)],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not found or deleted", str(response.json()))

    def test_create_rejects_soft_deleted_cohort_filter(self):
        from products.cohorts.backend.models.cohort import Cohort

        cohort = Cohort.objects.create(team=self.team, name="Stale", deleted=True)
        response = self.client.post(
            self._url(),
            {
                "name": "Stale Cohort",
                "analysis_level": "trace",
                "event_filters": [self._cohort_filter(cohort.id)],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not found or deleted", str(response.json()))

    def test_create_rejects_malformed_event_filters(self):
        response = self.client.post(
            self._url(),
            {"name": "Malformed", "analysis_level": "trace", "event_filters": {"key": "$ai_model"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json().get("attr"), "event_filters")
        self.assertEqual(ClusteringJob.objects.filter(team=self.team).count(), 0)

    @parameterized.expand(
        [
            ("bare_string", "$ai_model"),
            ("list_holding_a_string", ["$ai_model"]),
        ]
    )
    def test_list_still_serializes_a_row_holding_a_malformed_shape(self, name, stored_filters):
        # The column is an unvalidated JSONField and the config writer only checks for a
        # list, so an existing row can hold a shape the write path now rejects. The
        # config-to-job migration copied those values across, which is how a stored list
        # can hold a non-dict element.
        self._create_job(name=f"Legacy {name}", event_filters=stored_filters)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"][0]["event_filters"], stored_filters)

    def test_partial_update_rejects_missing_cohort_filter(self):
        job = self._create_job(name="Will be broken")
        response = self.client.patch(
            self._url(f"{job.id}/"),
            {"event_filters": [self._cohort_filter(999_999)]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        job.refresh_from_db()
        self.assertEqual(job.event_filters, [])


class TestClusteringJobSerializerValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("mapping", {"key": "$ai_model"}),
            ("list_of_strings", ["$ai_model"]),
            ("bare_string", "$ai_model"),
            ("number", 1),
            ("boolean", True),
        ]
    )
    def test_rejects_event_filters_that_are_not_a_list_of_objects(self, _name, value) -> None:
        serializer = ClusteringJobSerializer(data={"event_filters": value}, partial=True)
        assert not serializer.is_valid()
        assert "event_filters" in serializer.errors


class TestDefaultClusteringJobsOnTeamCreate(APIBaseTest):
    def test_does_not_enable_clustering_on_team_create(self):
        from posthog.models import Organization, Project, Team

        org = Organization.objects.create(name="signal-test")
        project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=org)
        team = Team.objects.create(id=project.id, project=project, organization=org)

        assert not ClusteringJob.objects.filter(team=team).exists()

    def test_no_extra_rows_on_team_update(self):
        from posthog.models import Organization, Project, Team

        org = Organization.objects.create(name="update-signal-test")
        project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=org)
        team = Team.objects.create(id=project.id, project=project, organization=org)

        baseline = ClusteringJob.objects.filter(team=team).count()
        team.name = "Renamed"
        team.save()

        assert ClusteringJob.objects.filter(team=team).count() == baseline


class TestClusteringRunWithJobId(APIBaseTest):
    """Tests for clustering_job_id param on the manual clustering run endpoint."""

    _RUN_URL_TEMPLATE = "/api/environments/{team_id}/llm_analytics/clustering_runs/"

    def _run_url(self) -> str:
        return self._RUN_URL_TEMPLATE.format(team_id=self.team.id)

    def _create_job(self, **kwargs) -> ClusteringJob:
        defaults = {
            "team": self.team,
            "name": "Test Job",
            "analysis_level": "trace",
            "event_filters": [],
            "enabled": True,
        }
        defaults.update(kwargs)
        return ClusteringJob.objects.create(**defaults)

    def _minimal_run_payload(self, **kwargs) -> dict:
        payload: dict = {}
        payload.update(kwargs)
        return payload

    @patch("posthoganalytics.feature_enabled", return_value=True)
    @patch("products.ai_observability.backend.api.clustering.sync_connect")
    def test_valid_clustering_job_id_overrides_event_filters(self, mock_connect, _mock_flag):
        mock_client = AsyncMock()
        mock_client.start_workflow = AsyncMock(return_value=AsyncMock(id="wf-1", result_run_id="run-1"))
        mock_connect.return_value = mock_client

        filters = [{"key": "$ai_model", "value": "gpt-4", "operator": "exact", "type": "event"}]
        job = self._create_job(analysis_level="generation", event_filters=filters)

        response = self.client.post(
            self._run_url(),
            self._minimal_run_payload(clustering_job_id=job.id),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        call_kwargs = mock_client.start_workflow.call_args
        workflow_inputs = call_kwargs[0][1]
        self.assertEqual(workflow_inputs.analysis_level, "generation")
        self.assertEqual(workflow_inputs.event_filters, filters)

    @parameterized.expand([("unknown",), ("evaluation",)])
    @patch("posthoganalytics.feature_enabled", return_value=True)
    @patch("products.ai_observability.backend.api.clustering.sync_connect")
    def test_unavailable_clustering_job_id_returns_404(self, target, mock_connect, _mock_flag):
        job_id = self._create_job(analysis_level=target).id if target == "evaluation" else uuid.uuid4()
        response = self.client.post(
            self._run_url(),
            self._minimal_run_payload(clustering_job_id=str(job_id)),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_connect.assert_not_called()

    @patch("posthoganalytics.feature_enabled", return_value=True)
    @patch("products.ai_observability.backend.api.clustering.sync_connect")
    def test_clustering_job_from_different_team_returns_404(self, mock_connect, _mock_flag):
        from posthog.models import Organization, Team

        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        other_job = ClusteringJob.objects.create(
            team=other_team,
            name="Other Team Job",
            analysis_level="trace",
            event_filters=[],
            enabled=True,
        )

        response = self.client.post(
            self._run_url(),
            self._minimal_run_payload(clustering_job_id=other_job.id),
            format="json",
        )
        # 403 or 404 — either way the cross-team job is not accessible
        self.assertIn(response.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND))
        mock_connect.assert_not_called()

    @patch("posthoganalytics.feature_enabled", return_value=True)
    @patch("products.ai_observability.backend.api.clustering.sync_connect")
    def test_no_clustering_job_id_uses_request_event_filters(self, mock_connect, _mock_flag):
        mock_client = AsyncMock()
        mock_client.start_workflow = AsyncMock(return_value=AsyncMock(id="wf-1", result_run_id="run-1"))
        mock_connect.return_value = mock_client

        request_filters = [{"key": "$ai_provider", "value": "openai", "operator": "exact", "type": "event"}]
        response = self.client.post(
            self._run_url(),
            self._minimal_run_payload(event_filters=request_filters),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        call_kwargs = mock_client.start_workflow.call_args
        workflow_inputs = call_kwargs[0][1]
        self.assertEqual(workflow_inputs.event_filters, request_filters)
