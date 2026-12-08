import uuid
import base64
import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone as django_timezone

from parameterized import parameterized
from rest_framework import status

from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.models import Organization, Team
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.storage.object_storage import ObjectStorageError

from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.contracts import ActionNotFound
from products.actions.backend.facade.testing import create_action, update_action
from products.autoresearch.backend.dataset.templates import TEMPLATES
from products.autoresearch.backend.dataset.validation import ValidationResult, ValidationWarning
from products.autoresearch.backend.facade import api
from products.autoresearch.backend.models import (
    AutoresearchIteration,
    AutoresearchModel,
    AutoresearchPipeline,
    AutoresearchProjectSettings,
    AutoresearchRun,
    AutoresearchSuggestion,
    AutoresearchTrainingRun,
)
from products.autoresearch.backend.presentation.views.serializers import (
    _POPULATION_KIND_REQUIRED_DAYS,
    POPULATION_KINDS,
    VALIDATION_WARNING_CODES,
    AutoresearchPipelineCreateSerializer,
    PopulationDefinitionField,
    ValidationWarningSerializer,
)
from products.autoresearch.backend.testing import TeamScopedTestMixin, fake_task_run_spend
from products.tasks.backend.facade.model_listing_testing import serve_gateway_listing
from products.tasks.backend.models import Task

MOCK_VALIDATION_OK = ValidationResult(
    can_proceed=True,
    requires_acknowledgement=False,
    estimated_training_rows=500,
    positive_count=100,
    negative_count=400,
    base_rate=0.2,
    inference_population_size=500,
    warnings=[],
)

MOCK_VALIDATION_ERROR = ValidationResult(
    can_proceed=False,
    requires_acknowledgement=False,
    estimated_training_rows=5,
    positive_count=5,
    negative_count=0,
    base_rate=1.0,
    inference_population_size=5,
    warnings=[
        ValidationWarning(code="low_volume", message="Only 5 users found.", severity="error"),
        ValidationWarning(code="low_positives", message="Only 5 positive examples.", severity="error"),
    ],
)


_VIEWS = "products.autoresearch.backend.presentation.views.views"
_FACADE = "products.autoresearch.backend.facade.api"


class TestAutoresearchPipelineAPI(TeamScopedTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.base_url = f"/api/projects/{self.team.pk}/autoresearch"
        self._flag_patcher = patch(
            "products.autoresearch.backend.access.posthoganalytics.feature_enabled",
            return_value=True,
        )
        self._flag_patcher.start()
        self.addCleanup(self._flag_patcher.stop)

    def _make_pipeline(self, **kwargs) -> AutoresearchPipeline:
        defaults = {
            "team": self.team,
            "created_by": self.user,
            "name": "Test Pipeline",
            "target_event": "$pageview",
            "horizon_days": 7,
            "iteration_budget": 50,
            "iteration_budget_remaining": 50,
        }
        defaults.update(kwargs)
        return AutoresearchPipeline.objects.create(**defaults)

    # ──────────────────────────────────────────── CRUD ────────────────────────────────────────────

    def test_create_pipeline(self):
        resp = self.client.post(
            f"{self.base_url}/",
            {"name": "My Pipeline", "target_event": "$signup", "horizon_days": 14},
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED
        data = resp.json()
        assert data["name"] == "My Pipeline"
        assert data["target_event"] == "$signup"
        assert data["status"] == "draft"
        # Auto-derived output property carries the horizon so same-target/different-horizon
        # pipelines don't $set the same person property.
        assert data["output_person_property"] == "predicted_p_signup_14d"
        # A new model scores without writing to person profiles until someone opts in.
        assert data["write_person_property"] is False
        assert AutoresearchPipeline.objects.filter(team=self.team, name="My Pipeline").exists()

    def test_create_pipeline_with_action_target(self):
        action = create_action(team=self.team, name="Interacted with file", steps_json=[{"event": "uploaded_file"}])
        resp = self.client.post(
            f"{self.base_url}/",
            {
                "name": "Action Pipeline",
                "target_definition": {"type": "action", "action_id": action.id},
                "horizon_days": 14,
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED, resp.json()
        data = resp.json()
        assert data["target_definition"] == {"type": "action", "action_id": action.id}
        # target_event is backfilled from the action name for display + property derivation.
        assert data["target_event"] == "Interacted with file"
        assert data["output_person_property"] == "predicted_p_interacted_with_file_14d"

    def test_create_pipeline_with_foreign_action_rejected(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        action = create_action(team=other_team, name="Foreign", steps_json=[{"event": "uploaded_file"}])
        resp = self.client.post(
            f"{self.base_url}/",
            {"name": "Bad", "target_definition": {"type": "action", "action_id": action.id}},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_pipeline_with_deleted_action_rejected(self):
        action = create_action(team=self.team, name="Gone", steps_json=[{"event": "uploaded_file"}], deleted=True)
        resp = self.client.post(
            f"{self.base_url}/",
            {"name": "Bad", "target_definition": {"type": "action", "action_id": action.id}},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.json()["attr"] == "target_definition"

    def test_create_pipeline_without_target_rejected(self):
        resp = self.client.post(f"{self.base_url}/", {"name": "No target"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_pipelines_for_team(self):
        self._make_pipeline(name="Pipeline A")
        self._make_pipeline(name="Pipeline B")
        resp = self.client.get(f"{self.base_url}/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["count"] == 2

    def test_list_reads_champions_in_one_query(self):
        validated = self._make_pipeline(name="Validated")
        AutoresearchModel.objects.create(
            pipeline=validated,
            role=AutoresearchModel.Role.ARCHIVED,
            model_recipe={"stub": True},
            recipe_hash="old",
            metrics={"realized": {"lift_at_10": 9.0, "prediction_date": "2026-01-01"}},
        )
        AutoresearchModel.objects.create(
            pipeline=validated,
            role=AutoresearchModel.Role.CHAMPION,
            model_recipe={"stub": True},
            recipe_hash="validated",
            holdout_score=0.81,
            realized_score=0.78,
            is_preliminary=False,
            metrics={"realized": {"lift_at_10": 2.4, "prediction_date": "2026-01-02"}},
        )
        preliminary = self._make_pipeline(name="Preliminary")
        AutoresearchModel.objects.create(
            pipeline=preliminary,
            role=AutoresearchModel.Role.CHAMPION,
            model_recipe={"stub": True},
            recipe_hash="preliminary",
            holdout_score=0.72,
            is_preliminary=True,
        )
        for name, n_positive in (("No positives", 0), ("Zero lift", 3)):
            AutoresearchModel.objects.create(
                pipeline=self._make_pipeline(name=name),
                role=AutoresearchModel.Role.CHAMPION,
                model_recipe={"stub": True},
                recipe_hash=name,
                holdout_score=0.81,
                realized_score=0.78,
                is_preliminary=False,
                metrics={"realized": {"n_positive": n_positive, "lift_at_10": 0.0, "prediction_date": "2026-01-02"}},
            )
        self._make_pipeline(name="Untrained")
        champion = AutoresearchModel.objects.get(pipeline=validated, role=AutoresearchModel.Role.CHAMPION)
        finished = AutoresearchTrainingRun.objects.create(pipeline=validated, status="completed", iteration_budget=5)
        for number, holdout in [(0, None), (1, 0.7), (2, 0.65), (3, 0.8)]:
            AutoresearchIteration.objects.create(
                pipeline=validated,
                training_run=finished,
                iteration_number=number,
                recipe_hash=f"a{number}",
                recipe_snapshot={},
                holdout_score=holdout,
                status="kept",
            )
        champion.source_training_run = finished
        champion.save(update_fields=["source_training_run"])
        archived = AutoresearchModel.objects.get(pipeline=validated, role=AutoresearchModel.Role.ARCHIVED)
        preliminary_champion = AutoresearchModel.objects.get(pipeline=preliminary)
        now = django_timezone.now()
        # The newest run with a Likely count belongs to the archived model, so the champion keeps its own.
        for model, minutes_ago, count in [(champion, 90, 10), (champion, 70, 12), (archived, 65, 99)]:
            AutoresearchRun.objects.create(
                pipeline=validated,
                model=model,
                run_type=AutoresearchRun.RunType.INFERENCE,
                status="completed",
                rows_scored=100,
                completed_at=now - timedelta(minutes=minutes_ago),
                metrics={
                    "prediction_date": "2026-01-01",
                    "horizon_days": 7,
                    "likely_count": count,
                    "likely_threshold": 0.6,
                },
            )
        # The earliest date that emitted rows sets the first check, whatever order the runs completed in.
        for prediction_date, horizon_days, rows_scored, minutes_ago in [
            ("2026-01-05", 7, 40, 30),
            ("2026-01-03", 7, 30, 20),
            ("2026-01-01", 7, 0, 10),
        ]:
            AutoresearchRun.objects.create(
                pipeline=preliminary,
                model=preliminary_champion,
                run_type=AutoresearchRun.RunType.INFERENCE,
                status="completed",
                rows_scored=rows_scored,
                completed_at=now - timedelta(minutes=minutes_ago),
                metrics={"prediction_date": prediction_date, "horizon_days": horizon_days},
            )
        coverage = {
            "population": 400,
            "with_score": 300,
            "never_scored": 100,
            "age_days_avg": 1.5,
            "age_days_p50": 1.0,
            "age_days_p90": 3.0,
            "age_days_max": 4.0,
            "lookback_days": 30,
        }
        # The newest run, a backfill or shadow run, has no coverage, so the pipeline keeps the older measure.
        for rows_scored, minutes_ago, metrics in [(100, 60, {"coverage": coverage}), (250, 5, {})]:
            AutoresearchRun.objects.create(
                pipeline=validated,
                run_type=AutoresearchRun.RunType.INFERENCE,
                status="completed",
                rows_scored=rows_scored,
                completed_at=now - timedelta(minutes=minutes_ago),
                metrics=metrics,
            )
        for prediction_date, auc, minutes_ago in [
            ("2026-01-02", 0.7, 30),
            ("2026-01-01", 0.6, 20),
            ("2026-01-02", 0.75, 10),
        ]:
            AutoresearchRun.objects.create(
                pipeline=validated,
                run_type=AutoresearchRun.RunType.VALIDATION,
                status="completed",
                completed_at=now - timedelta(minutes=minutes_ago),
                metrics={"prediction_date": prediction_date, "per_model": {str(champion.pk): {"realized_auc": auc}}},
            )
        live_task_id, live_task_run_id = uuid.uuid4(), uuid.uuid4()
        live = AutoresearchTrainingRun.objects.create(
            pipeline=preliminary,
            status="running",
            iteration_budget=8,
            task_id=live_task_id,
            task_run_id=live_task_run_id,
        )
        for number, holdout, description in [(0, 0.72, "baseline"), (1, 0.69, "try fewer features")]:
            AutoresearchIteration.objects.create(
                pipeline=preliminary,
                training_run=live,
                iteration_number=number,
                recipe_hash=f"r{number}",
                recipe_snapshot={},
                holdout_score=holdout,
                status="kept" if number == 0 else "discarded",
                agent_description=description,
                summary=f"Plain {description}",
            )

        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(f"{self.base_url}/")

        assert resp.status_code == status.HTTP_200_OK
        assert sum("autoresearchmodel" in q["sql"].lower() for q in queries.captured_queries) == 1
        by_name = {row["name"]: row for row in resp.json()["results"]}
        assert {
            name: (
                row["people_scored"],
                row["training_run_count"],
                row["experiment_count"],
                row["champion_realized_auc_trend"],
                row["live_training_run"] and {k: v for k, v in row["live_training_run"].items() if k != "id"},
            )
            for name, row in by_name.items()
        } == {
            "Validated": (
                250,
                1,
                4,
                [
                    {"prediction_date": "2026-01-01", "realized_auc": 0.6},
                    {"prediction_date": "2026-01-02", "realized_auc": 0.75},
                ],
                None,
            ),
            "Preliminary": (
                0,
                1,
                2,
                [],
                {
                    "task_id": str(live_task_id),
                    "task_run_id": str(live_task_run_id),
                    "task_url": f"/tasks/{live_task_id}",
                    "iteration_budget": 8,
                    "experiment_count": 2,
                    "best_holdout_score": 0.72,
                    "latest_agent_description": "try fewer features",
                    "latest_summary": "Plain try fewer features",
                    "trend": [
                        {"iteration_number": 0, "best_holdout_score": 0.72},
                        {"iteration_number": 1, "best_holdout_score": 0.72},
                    ],
                },
            ),
            "No positives": (None, 0, 0, [], None),
            "Zero lift": (None, 0, 0, [], None),
            "Untrained": (None, 0, 0, [], None),
        }

        busy = self._make_pipeline(name="Busy")
        busy_run = AutoresearchTrainingRun.objects.create(pipeline=busy, status="running", iteration_budget=3)
        AutoresearchIteration.objects.create(
            pipeline=busy, training_run=busy_run, iteration_number=0, recipe_hash="b", recipe_snapshot={}, status="kept"
        )
        with CaptureQueriesContext(connection) as more_queries:
            more_resp = self.client.get(f"{self.base_url}/")

        def autoresearch_queries(captured: CaptureQueriesContext) -> int:
            return sum('"autoresearch_' in q["sql"] for q in captured.captured_queries)

        assert autoresearch_queries(more_queries) == autoresearch_queries(queries)
        busy_live = next(row for row in more_resp.json()["results"] if row["name"] == "Busy")["live_training_run"]
        assert {k: busy_live[k] for k in ("task_id", "task_run_id", "task_url")} == {
            "task_id": None,
            "task_run_id": None,
            "task_url": None,
        }
        assert {name: row["coverage"] for name, row in by_name.items()} == {
            "Validated": coverage,
            "Preliminary": None,
            "No positives": None,
            "Zero lift": None,
            "Untrained": None,
        }
        assert {
            name: (
                row["champion_holdout_auc"],
                row["champion_realized_auc"],
                row["champion_lift_at_10"],
                row["champion_is_preliminary"],
            )
            for name, row in by_name.items()
        } == {
            "Validated": (0.81, 0.78, 2.4, False),
            "Preliminary": (0.72, None, None, True),
            "No positives": (0.81, 0.78, None, False),
            "Zero lift": (0.81, 0.78, 0.0, False),
            "Untrained": (None, None, None, None),
        }

        assert {
            name: (
                row["champion_training_trend"],
                row["likely_count"],
                row["likely_threshold"],
                row["first_check_expected_at"],
            )
            for name, row in by_name.items()
        } == {
            "Validated": (
                [
                    {"iteration_number": 1, "best_holdout_score": 0.7},
                    {"iteration_number": 2, "best_holdout_score": 0.7},
                    {"iteration_number": 3, "best_holdout_score": 0.8},
                ],
                12,
                0.6,
                None,
            ),
            "Preliminary": ([], None, None, "2026-01-10T01:00:00Z"),
            "No positives": ([], None, None, None),
            "Zero lift": ([], None, None, None),
            "Untrained": ([], None, None, None),
        }

    def test_archived_pipelines_excluded_from_list(self):
        self._make_pipeline(name="Active")
        self._make_pipeline(name="Archived", status=AutoresearchPipeline.Status.ARCHIVED)
        resp = self.client.get(f"{self.base_url}/")
        assert resp.json()["count"] == 1
        assert resp.json()["results"][0]["name"] == "Active"

    def test_retrieve_pipeline(self):
        pipeline = self._make_pipeline()
        resp = self.client.get(f"{self.base_url}/{pipeline.id}/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["id"] == str(pipeline.id)
        assert resp.json()["target_definition"] == {"type": "event"}

    def test_retrieve_pipeline_while_the_model_listing_is_unavailable(self):
        pipeline = self._make_pipeline()

        with serve_gateway_listing(()):
            resp = self.client.get(f"{self.base_url}/{pipeline.id}/")

        assert resp.status_code == status.HTTP_200_OK, resp.json()

    @parameterized.expand(
        [
            ("first_champion_rolled_back", AutoresearchPipeline.Status.BOOTSTRAPPING, False, "The champion fit failed"),
            ("champion_live", AutoresearchPipeline.Status.RUNNING, True, None),
        ]
    )
    def test_retrieve_explains_why_no_model_is_live(
        self, _name: str, pipeline_status: str, has_champion: bool, expected_reason: str | None
    ) -> None:
        pipeline = self._make_pipeline(status=pipeline_status)
        run = AutoresearchTrainingRun.objects.create(
            pipeline=pipeline, status=AutoresearchTrainingRun.Status.COMPLETED, iteration_budget=5
        )
        AutoresearchModel.objects.create(
            pipeline=pipeline,
            source_training_run=run,
            role=AutoresearchModel.Role.CHALLENGER,
            model_recipe={"stub": True},
            recipe_hash="rolled-back",
            metrics={"not_promoted_reason": "The champion fit failed"},
        )
        if has_champion:
            AutoresearchModel.objects.create(
                pipeline=pipeline, role=AutoresearchModel.Role.CHAMPION, model_recipe={"stub": True}, recipe_hash="live"
            )

        resp = self.client.get(f"{self.base_url}/{pipeline.id}/")

        assert resp.json()["not_promoted_reason"] == expected_reason

    def test_other_team_cannot_access_pipeline(self):
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        pipeline = AutoresearchPipeline.objects.create(
            team=other_team,
            created_by=self.user,
            name="Other Team Pipeline",
            target_event="$click",
            iteration_budget=50,
            iteration_budget_remaining=50,
        )
        resp = self.client.get(f"/api/projects/{other_team.pk}/autoresearch/{pipeline.id}/")
        assert resp.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)

    # ──────────────────────────────────────── lifecycle actions ────────────────────────────────────

    def test_pause_and_resume_pipeline(self):
        pipeline = self._make_pipeline(status=AutoresearchPipeline.Status.RUNNING)
        resp = self.client.post(f"{self.base_url}/{pipeline.id}/pause/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["status"] == "paused"

        resp2 = self.client.post(f"{self.base_url}/{pipeline.id}/resume/")
        assert resp2.status_code == status.HTTP_200_OK
        assert resp2.json()["status"] == "running"

    @parameterized.expand(
        [
            ("resume_running", "resume", AutoresearchPipeline.Status.RUNNING, None),
            ("pause_draft", "pause", AutoresearchPipeline.Status.DRAFT, None),
            ("pause_bootstrapping", "pause", AutoresearchPipeline.Status.BOOTSTRAPPING, None),
            ("archive_while_training", "archive", AutoresearchPipeline.Status.RUNNING, "running"),
            ("archive_while_pending", "archive", AutoresearchPipeline.Status.RUNNING, "pending"),
        ]
    )
    def test_refused_lifecycle_transition_returns_400(
        self, _name: str, verb: str, start: AutoresearchPipeline.Status, run_status: str | None
    ):
        pipeline = self._make_pipeline(status=start)
        if run_status:
            AutoresearchTrainingRun.objects.create(pipeline=pipeline, status=run_status, iteration_budget=50)
        resp = self.client.post(f"{self.base_url}/{pipeline.id}/{verb}/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        pipeline.refresh_from_db()
        assert pipeline.status == start

    @parameterized.expand(
        [
            ("pause", "post", "pause/"),
            ("resume", "post", "resume/"),
            ("archive", "post", "archive/"),
            ("score", "post", "score/"),
            ("validate_online", "post", "validate_online/"),
            ("patch", "patch", ""),
            ("delete", "delete", ""),
        ]
    )
    def test_sandbox_origin_cannot_change_a_pipeline(self, verb: str, method: str, suffix: str):
        start = AutoresearchPipeline.Status.PAUSED if verb == "resume" else AutoresearchPipeline.Status.RUNNING
        pipeline = self._make_pipeline(status=start)
        with patch(f"{_VIEWS}.is_sandbox_origin_request", return_value=True):
            resp = getattr(self.client, method)(f"{self.base_url}/{pipeline.id}/{suffix}", {"name": "x"}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        pipeline.refresh_from_db()
        assert (pipeline.status, pipeline.name) == (start, "Test Pipeline")

    def test_sandbox_origin_cannot_open_a_training_run(self):
        pipeline = self._make_pipeline()
        with patch(f"{_VIEWS}.is_sandbox_origin_request", return_value=True):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/training_runs/", {}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert not AutoresearchTrainingRun.objects.for_team(self.team.pk).filter(pipeline=pipeline).exists()

    def _sandbox_task_id(self, origin_product: str, team: Team | None = None) -> uuid.UUID:
        return Task.objects.create(
            team=team or self.team,
            title="t",
            description="d",
            origin_product=origin_product,
            created_by=self.user,
        ).id

    def _as_sandbox_task(self, task_id: uuid.UUID | None):
        token = MagicMock(sandbox_task_id=task_id)
        return (
            patch(f"{_VIEWS}.is_sandbox_origin_request", return_value=True),
            patch(f"{_VIEWS}.get_oauth_access_token", return_value=token),
        )

    @parameterized.expand(
        [
            ("create", "post", "", {"name": "New", "target_event": "$signup"}, status.HTTP_201_CREATED),
            ("patch", "patch", "{id}/", {"name": "Renamed"}, status.HTTP_200_OK),
            ("archive", "post", "{id}/archive/", {}, status.HTTP_200_OK),
        ]
    )
    def test_user_driven_sandbox_can_change_a_pipeline(
        self, _name: str, method: str, suffix: str, body: dict, expected: int
    ):
        pipeline = self._make_pipeline()
        sandbox, token = self._as_sandbox_task(self._sandbox_task_id(Task.OriginProduct.POSTHOG_AI))
        with sandbox, token:
            resp = getattr(self.client, method)(f"{self.base_url}/{suffix.format(id=pipeline.id)}", body, format="json")
        assert resp.status_code == expected, resp.json()

    @parameterized.expand(
        [
            ("training_agent", Task.OriginProduct.AUTORESEARCH, False),
            ("task_in_another_team", Task.OriginProduct.POSTHOG_AI, True),
            ("no_task_on_token", None, False),
        ]
    )
    def test_training_agent_or_unresolved_sandbox_cannot_create_a_pipeline(
        self, _name: str, origin_product: str | None, other_team: bool
    ):
        task_id = None
        if origin_product is not None:
            team = Team.objects.create(organization=self.organization) if other_team else None
            task_id = self._sandbox_task_id(origin_product, team=team)
        sandbox, token = self._as_sandbox_task(task_id)
        with sandbox, token:
            resp = self.client.post(f"{self.base_url}/", {"name": "New", "target_event": "$signup"}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert not AutoresearchPipeline.objects.for_team(self.team.pk).filter(name="New").exists()

    @parameterized.expand(
        [
            ("training_agent", Task.OriginProduct.AUTORESEARCH, "agent"),
            ("user_driven_sandbox", Task.OriginProduct.POSTHOG_AI, "user"),
            ("person", None, "user"),
        ]
    )
    def test_a_suggestion_from_the_training_agent_is_an_agent_suggestion(
        self, _name: str, origin_product: str | None, expected_source: str
    ):
        pipeline = self._make_pipeline(status=AutoresearchPipeline.Status.RUNNING)
        url = f"{self.base_url}/{pipeline.id}/suggestions/"
        body = {"prompt": "Try recency features"}
        if origin_product is None:
            resp = self.client.post(url, body, format="json")
        else:
            sandbox, token = self._as_sandbox_task(self._sandbox_task_id(origin_product))
            with sandbox, token:
                resp = self.client.post(url, body, format="json")

        # Only a person's suggestion ends a pipeline's refresh mode.
        assert resp.status_code == status.HTTP_201_CREATED, resp.json()
        assert resp.json()["source"] == expected_source

    def test_user_driven_sandbox_cannot_start_training(self):
        pipeline = self._make_pipeline()
        sandbox, token = self._as_sandbox_task(self._sandbox_task_id(Task.OriginProduct.POSTHOG_AI))
        with sandbox, token, patch("products.autoresearch.backend.training.runner.run_training") as mock_run_training:
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert "Start training from the pipeline's page" in resp.json()["detail"]
        mock_run_training.assert_not_called()

    def test_sandbox_origin_can_still_read_pipelines(self):
        pipeline = self._make_pipeline()
        with patch(f"{_VIEWS}.is_sandbox_origin_request", return_value=True):
            assert self.client.get(f"{self.base_url}/{pipeline.id}/").status_code == status.HTTP_200_OK

    @parameterized.expand([("idle", None, 204), ("training", "running", 400), ("pending", "pending", 400)])
    def test_delete_pipeline_is_refused_while_training(self, _name: str, run_status: str | None, expected: int):
        pipeline = self._make_pipeline(status=AutoresearchPipeline.Status.RUNNING)
        if run_status:
            AutoresearchTrainingRun.objects.create(pipeline=pipeline, status=run_status, iteration_budget=50)
        resp = self.client.delete(f"{self.base_url}/{pipeline.id}/")
        assert resp.status_code == expected
        still_there = AutoresearchPipeline.objects.for_team(self.team.pk).filter(pk=pipeline.pk).exists()
        assert still_there == (expected != 204)

    def test_archive_pipeline(self):
        pipeline = self._make_pipeline()
        resp = self.client.post(f"{self.base_url}/{pipeline.id}/archive/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["status"] == "archived"
        pipeline.refresh_from_db()
        assert pipeline.status == AutoresearchPipeline.Status.ARCHIVED

    @parameterized.expand(
        [
            ("turned_off", True, "patch", True, True),
            ("already_off", False, "patch", False, False),
            ("archived_while_on", True, "archive", True, True),
            ("archived_while_off", False, "archive", False, False),
            ("paused_while_on", True, "pause", False, False),
            ("deleted_while_on", True, "delete", True, False),
        ]
    )
    def test_property_cleanup_starts_only_when_a_writing_pipeline_stops(
        self, _name: str, writing: bool, change: str, starts_cleanup: bool, records_run: bool
    ):
        pipeline = self._make_pipeline(
            status=AutoresearchPipeline.Status.RUNNING,
            output_person_property="predicted_p_pageview_7d",
            write_person_property=writing,
        )
        url = f"{self.base_url}/{pipeline.id}/"
        with (
            patch(f"{_FACADE}._start_property_cleanup") as start_cleanup,
            self.captureOnCommitCallbacks(execute=True),
        ):
            if change == "patch":
                resp = self.client.patch(url, {"write_person_property": False}, format="json")
            elif change == "delete":
                resp = self.client.delete(url)
            else:
                resp = self.client.post(f"{url}{change}/")
        assert resp.status_code in (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT), resp.content

        assert start_cleanup.called == starts_cleanup
        cleanup_runs = AutoresearchRun.objects.for_team(self.team.pk).filter(
            run_type=AutoresearchRun.RunType.PROPERTY_CLEANUP
        )
        assert cleanup_runs.count() == (1 if records_run else 0)
        if starts_cleanup:
            kwargs = start_cleanup.call_args.kwargs
            assert kwargs["output_property"] == "predicted_p_pageview_7d"
            assert kwargs["pipeline_id"] == str(pipeline.pk)
            assert kwargs["user_id"] == self.user.pk
            assert (kwargs["run"] is not None) == records_run

    def test_train_archived_pipeline_returns_404(self):
        pipeline = self._make_pipeline(status=AutoresearchPipeline.Status.ARCHIVED)
        # Archived pipelines are excluded from the queryset so the endpoint returns 404
        resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_score_archived_pipeline_returns_404(self):
        pipeline = self._make_pipeline(status=AutoresearchPipeline.Status.ARCHIVED)
        resp = self.client.post(f"{self.base_url}/{pipeline.id}/score/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand([("no_champion", False), ("paused", True)])
    def test_score_refused_returns_400(self, _name: str, paused: bool):
        pipeline = self._make_trained_pipeline() if paused else self._make_pipeline()
        pipeline.status = AutoresearchPipeline.Status.PAUSED if paused else AutoresearchPipeline.Status.RUNNING
        pipeline.save(update_fields=["status"])
        with patch(f"{_FACADE}._start_inference_workflow") as mock_start:
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/score/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        mock_start.assert_not_called()
        assert not AutoresearchRun.objects.for_team(self.team.pk).filter(pipeline=pipeline).exists()

    @parameterized.expand(
        [
            ("nothing_running_starts_a_run", None, True),
            ("a_running_run_is_returned", timedelta(minutes=1), False),
            ("a_stale_running_run_does_not_block", timedelta(hours=6), True),
        ]
    )
    def test_score_starts_one_background_run(self, _name: str, running_age: timedelta | None, starts: bool):
        pipeline = self._make_trained_pipeline()
        existing = None
        if running_age is not None:
            existing = AutoresearchRun.objects.create(
                pipeline=pipeline,
                run_type=AutoresearchRun.RunType.INFERENCE,
                status=AutoresearchRun.Status.RUNNING,
                started_at=django_timezone.now() - running_age,
            )
        with patch(f"{_FACADE}._start_inference_workflow") as mock_start:
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/score/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["status"] == "running"
        if not starts:
            assert existing is not None
            assert resp.json()["id"] == str(existing.id)
            mock_start.assert_not_called()
            return
        assert existing is None or resp.json()["id"] != str(existing.id)
        mock_start.assert_called_once()
        assert mock_start.call_args.kwargs["run_id"] == resp.json()["id"]
        assert mock_start.call_args.kwargs["user_id"] == self.user.id

    def test_score_fails_the_run_when_the_workflow_cannot_start(self):
        pipeline = self._make_trained_pipeline()
        with patch(f"{_FACADE}._start_inference_workflow", side_effect=RuntimeError("temporal down")):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/score/")
        assert resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        run = AutoresearchRun.objects.for_team(self.team.pk).get(pipeline=pipeline)
        assert run.status == AutoresearchRun.Status.FAILED
        assert "temporal down" in run.error

    # ─────────────────────────────────────── validate action ──────────────────────────────────────

    @patch(
        "products.autoresearch.backend.facade.api._validate_pipeline_definition",
        return_value=MOCK_VALIDATION_OK,
    )
    def test_validate_pipeline_success(self, _mock: MagicMock):
        resp = self.client.post(
            f"{self.base_url}/validate/",
            {"target_event": "$signup", "horizon_days": 7},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["can_proceed"] is True
        assert data["base_rate"] == pytest.approx(0.2)
        assert data["warnings"] == []
        assert _mock.call_args.kwargs["user"] == self.user

    @patch(
        "products.autoresearch.backend.facade.api._validate_pipeline_definition",
        return_value=MOCK_VALIDATION_ERROR,
    )
    def test_validate_pipeline_with_errors(self, _mock: MagicMock):
        resp = self.client.post(
            f"{self.base_url}/validate/",
            {"target_event": "$rare_event", "horizon_days": 7},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["can_proceed"] is False
        assert len(data["warnings"]) == 2
        assert data["warnings"][0]["severity"] == "error"

    @parameterized.expand(
        [
            ("timeout", ClickHouseQueryTimeOut(), "too_expensive"),
            ("unexpected", RuntimeError("boom"), "unavailable"),
        ]
    )
    def test_validate_reports_why_the_check_did_not_run(self, _name: str, exc: Exception, expected_code: str):
        with patch("products.autoresearch.backend.dataset.validation.run_hogql_rows", side_effect=exc):
            resp = self.client.post(f"{self.base_url}/validate/", {"target_event": "$signup"}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["can_proceed"] is False
        assert data["error_code"] == expected_code
        assert data["error"]

    @parameterized.expand(
        [
            ("missing_target", {}),
            ("list_shaped_target_definition", {"target_event": "$signup", "target_definition": [1]}),
        ]
    )
    def test_validate_rejects(self, _name: str, body: dict):
        resp = self.client.post(f"{self.base_url}/validate/", body, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("omitted", {}, {"kind": "ever_performed_target"}),
            ("empty", {"inference_population": {}}, {"kind": "ever_performed_target"}),
            ("given", {"inference_population": {"kind": "person_first_seen_within_days", "days": 14}}, None),
        ]
    )
    @patch(
        "products.autoresearch.backend.facade.api._validate_pipeline_definition",
        return_value=MOCK_VALIDATION_OK,
    )
    def test_validate_previews_the_population_creation_would_store(
        self, _name: str, extra: dict, expected: dict | None, _mock: MagicMock
    ):
        body = {"target_event": "$signup", "training_population": {"kind": "ever_performed_target"}, **extra}
        resp = self.client.post(f"{self.base_url}/validate/", body, format="json")
        assert resp.status_code == status.HTTP_200_OK
        expected = expected if expected is not None else extra["inference_population"]
        assert _mock.call_args.kwargs["inference_population"] == expected

    @parameterized.expand(
        [
            ("validate", "validate", {"target_event": "$signup"}),
            ("resolve_template", "resolve-template", {"template_key": "likely_active_soon"}),
        ]
    )
    @patch(
        "products.autoresearch.backend.dataset.templates.resolve_activity_event",
        return_value=("$pageview", []),
    )
    @patch(
        "products.autoresearch.backend.facade.api._validate_pipeline_definition",
        return_value=MOCK_VALIDATION_OK,
    )
    def test_query_backed_helpers_need_the_query_scope(
        self, _name: str, path: str, body: dict, _validate: MagicMock, _resolve: MagicMock
    ):
        self.client.logout()
        read_only = self.create_personal_api_key_with_scopes(["autoresearch:read"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {read_only}")
        assert (
            self.client.post(f"{self.base_url}/{path}/", body, format="json").status_code == status.HTTP_403_FORBIDDEN
        )
        with_query = self.create_personal_api_key_with_scopes(["autoresearch:read", "query:read"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {with_query}")
        assert self.client.post(f"{self.base_url}/{path}/", body, format="json").status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("validate", "validate/", ["autoresearch:read", "query:read"], status.HTTP_200_OK),
            ("create", "", ["autoresearch:write"], status.HTTP_201_CREATED),
        ]
    )
    @patch(
        "products.autoresearch.backend.facade.api._validate_pipeline_definition",
        return_value=MOCK_VALIDATION_OK,
    )
    def test_action_targets_need_the_action_scope(
        self, _name: str, path: str, scopes: list[str], ok_status: int, _mock: MagicMock
    ):
        action = create_action(team=self.team, name="Interacted with file", steps_json=[{"event": "uploaded_file"}])
        body = {"name": "Action Pipeline", "target_definition": {"type": "action", "action_id": action.id}}
        self.client.logout()
        without = self.create_personal_api_key_with_scopes(scopes)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {without}")
        resp = self.client.post(f"{self.base_url}/{path}", body, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.json()["attr"] == "target_definition"
        with_action = self.create_personal_api_key_with_scopes([*scopes, "action:read"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {with_action}")
        assert self.client.post(f"{self.base_url}/{path}", body, format="json").status_code == ok_status

    @parameterized.expand(
        [
            ("validate", "validate/", False, status.HTTP_400_BAD_REQUEST),
            ("create", "", False, status.HTTP_400_BAD_REQUEST),
            ("update_keeping_the_stored_action", "", True, status.HTTP_200_OK),
        ]
    )
    @patch(
        "products.autoresearch.backend.facade.api._validate_pipeline_definition",
        return_value=MOCK_VALIDATION_OK,
    )
    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_action_targets_need_viewer_access_to_the_action(
        self, _name: str, path: str, stored: bool, expected_status: int, _mock: MagicMock
    ):
        action = create_action(
            team=self.team, name="Interacted with file", steps_json=[{"event": "uploaded_file"}], created_by=self.user
        )
        AccessControl.objects.create(team=self.team, resource="action", resource_id=str(action.id), access_level="none")
        body = {"name": "Action Pipeline", "target_definition": {"type": "action", "action_id": action.id}}
        if stored:
            created = self.client.post(f"{self.base_url}/", body, format="json")
            assert created.status_code == status.HTTP_201_CREATED, created.json()
        self.client.force_login(self._create_user("member@example.com"))

        if stored:
            resp = self.client.patch(f"{self.base_url}/{created.json()['id']}/", body, format="json")
        else:
            resp = self.client.post(f"{self.base_url}/{path}", body, format="json")

        assert resp.status_code == expected_status, resp.json()

    @parameterized.expand(
        [
            ("score_query", "score", ["autoresearch:write", "person:write"], ["query:read"]),
            ("score_person", "score", ["autoresearch:write", "query:read"], ["person:write"]),
            ("validate_online", "validate_online", ["autoresearch:write"], ["query:read"]),
            ("train", "train", ["autoresearch:write", "query:read"], ["insight:read"]),
        ]
    )
    def test_data_reading_actions_need_the_read_scopes(
        self, _name: str, path: str, partial: list[str], rest: list[str]
    ):
        missing = f"{self.base_url}/{uuid.uuid4()}/{path}/"
        self.client.logout()
        without = self.create_personal_api_key_with_scopes(partial)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {without}")
        assert self.client.post(missing).status_code == status.HTTP_403_FORBIDDEN
        with_all = self.create_personal_api_key_with_scopes([*partial, *rest])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {with_all}")
        assert self.client.post(missing).status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("patch_person_writes", "patch", "", {"write_person_property": False}, None, True),
            ("patch_other_fields", "patch", "", {"name": "Renamed"}, None, False),
            ("create_with_person_writes", "post", None, {"write_person_property": True}, None, True),
            ("archive_writing_pipeline", "post", "archive/", None, True, True),
            ("archive_other_pipeline", "post", "archive/", None, False, False),
            ("delete_writing_pipeline", "delete", "", None, True, True),
        ]
    )
    def test_person_writes_need_person_write(
        self,
        _name: str,
        method: str,
        suffix: str | None,
        body: dict | None,
        pipeline_writes: bool | None,
        needs_person_write: bool,
    ):
        if suffix is None:
            url = f"{self.base_url}/"
        else:
            pipeline_id = (
                self._make_pipeline(
                    status=AutoresearchPipeline.Status.RUNNING,
                    output_person_property="predicted_p_pageview_7d",
                    write_person_property=pipeline_writes,
                ).id
                if pipeline_writes is not None
                else uuid.uuid4()
            )
            url = f"{self.base_url}/{pipeline_id}/{suffix}"
        self.client.logout()
        with patch(f"{_FACADE}._start_property_cleanup"):
            for scopes, refused in (
                (["autoresearch:write"], needs_person_write),
                (["autoresearch:write", "person:write"], False),
            ):
                key = self.create_personal_api_key_with_scopes(scopes)
                self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
                resp = getattr(self.client, method)(url, body, format="json")
                assert (resp.status_code == status.HTTP_403_FORBIDDEN) == refused, (scopes, resp.content)

    @parameterized.expand([("create", "post", False), ("update", "put", True), ("partial_update", "patch", True)])
    def test_non_object_body_is_a_validation_error(self, _name: str, method: str, existing: bool):
        url = f"{self.base_url}/{self._make_pipeline().id}/" if existing else f"{self.base_url}/"
        for body in ("null", "[]"):
            resp = getattr(self.client, method)(url, body, content_type="application/json")
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, (body, resp.content)

    @parameterized.expand(
        [
            ("while_writing", True, {}, status.HTTP_400_BAD_REQUEST),
            ("while_off", False, {}, status.HTTP_200_OK),
            ("while_turning_writes_off", True, {"write_person_property": False}, status.HTTP_200_OK),
            ("blank_while_writing", True, {"output_person_property": ""}, status.HTTP_400_BAD_REQUEST),
            (
                "blank_while_turning_writes_on",
                False,
                {"output_person_property": "", "write_person_property": True},
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    def test_renaming_the_person_property_needs_writes_off(self, _name: str, writing: bool, extra: dict, expected: int):
        pipeline = self._make_pipeline(
            status=AutoresearchPipeline.Status.RUNNING,
            output_person_property="predicted_p_pageview_7d",
            write_person_property=writing,
        )
        with patch(f"{_FACADE}._start_property_cleanup"):
            resp = self.client.patch(
                f"{self.base_url}/{pipeline.id}/",
                {"output_person_property": "predicted_p_pageview_renamed", **extra},
                format="json",
            )
        assert resp.status_code == expected, resp.content
        pipeline.refresh_from_db()
        renamed = expected == status.HTTP_200_OK
        assert (pipeline.output_person_property == "predicted_p_pageview_renamed") == renamed

    # ──────────────────────────────────────── train action ────────────────────────────────────────

    @parameterized.expand(
        [
            ("standard_organization", None, "none"),
            ("startup_program_organization", "Startup", "none"),
            ("prepaid_credits_organization", None, "active"),
        ]
    )
    def test_start_training(self, _name: str, startup_program_label: str | None, prepaid_credit_state: str):
        pipeline = self._make_pipeline(iterations_per_run=8)
        funding = MagicMock(startup_program_label=startup_program_label, prepaid_credit_state=prepaid_credit_state)

        # The run must not exist before the call: the endpoint rejects pipelines that
        # already have a live run, so the mock creates it the way run_training would.
        def _fake_run_training(
            *, pipeline: AutoresearchPipeline, iteration_budget: int, user_id: Any, kickoff_reason: str, limits: Any
        ):
            return AutoresearchTrainingRun.objects.create(
                pipeline=pipeline,
                status=AutoresearchTrainingRun.Status.RUNNING,
                iteration_budget=iteration_budget,
                kickoff_reason=kickoff_reason,
            )

        with (
            patch("ee.billing.billing_manager.BillingManager.get_funding_status", return_value=funding),
            patch("products.autoresearch.backend.training.runner.run_training", side_effect=_fake_run_training),
        ):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")

        assert resp.status_code == status.HTTP_200_OK, resp.content
        data = resp.json()
        assert data["status"] == "running"
        assert data["iteration_budget"] == 8
        assert data["kickoff_reason"] == "manual"

    @parameterized.expand(
        [
            ("train", status.HTTP_200_OK),
            ("training_runs", status.HTTP_201_CREATED),
            ("validate_online", status.HTTP_200_OK),
            # No champion, so the scoped caller gets past the scope check to the champion refusal.
            ("score", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_action_target_actions_need_the_action_scope(self, path: str, ok_status: int):
        action = create_action(team=self.team, name="Uploaded", steps_json=[{"event": "uploaded_file"}])
        pipeline = self._make_pipeline(
            target_event="Uploaded", target_definition={"type": "action", "action_id": action.id}
        )
        scopes = ["autoresearch:write", "query:read", "insight:read", "person:write"]
        self.client.logout()
        without = self.create_personal_api_key_with_scopes(scopes)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {without}")
        real_get_pipeline = api.get_pipeline
        # An unlocked read that still sees the old event target must not decide the scope check.
        with (
            patch(
                "products.autoresearch.backend.facade.api.get_pipeline",
                side_effect=lambda *a, **kw: dataclasses.replace(
                    real_get_pipeline(*a, **kw), target_definition={"type": "event"}
                ),
            ),
            patch("products.autoresearch.backend.training.runner.run_training") as mock_run_training,
        ):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/{path}/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.json()["attr"] == "target_definition"
        mock_run_training.assert_not_called()
        assert not AutoresearchTrainingRun.objects.for_team(self.team.pk).filter(pipeline=pipeline).exists()

        with_action = self.create_personal_api_key_with_scopes([*scopes, "action:read"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {with_action}")
        with patch(
            "products.autoresearch.backend.training.runner.run_training",
            side_effect=lambda **kw: AutoresearchTrainingRun.objects.create(
                pipeline=kw["pipeline"], status=AutoresearchTrainingRun.Status.RUNNING, iteration_budget=5
            ),
        ):
            assert self.client.post(f"{self.base_url}/{pipeline.id}/{path}/").status_code == ok_status

    @parameterized.expand(
        [
            ("organization_deactivated", "organization_deactivated"),
            ("ai_data_processing_off", "ai_data_processing_not_approved"),
            ("ai_data_processing_unset", "ai_data_processing_not_approved"),
            ("outside_the_rollout", "permission_denied"),
            ("sandbox_origin", "permission_denied"),
        ]
    )
    def test_start_training_is_refused_by_the_launch_gate(self, refusal: str, expected_code: str):
        pipeline = self._make_pipeline()
        if refusal == "organization_deactivated":
            self.organization.is_active = False
            self.organization.save()
        if refusal.startswith("ai_data_processing"):
            self.organization.is_ai_data_processing_approved = False if refusal.endswith("off") else None
            self.organization.save()
        with (
            patch(
                "products.autoresearch.backend.access.posthoganalytics.feature_enabled",
                return_value=refusal != "outside_the_rollout",
            ),
            patch(f"{_VIEWS}.is_sandbox_origin_request", return_value=refusal == "sandbox_origin"),
            patch("products.autoresearch.backend.training.runner.run_training") as mock_run_training,
        ):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        body = resp.json()
        assert body["code"] == expected_code
        assert body["detail"]
        mock_run_training.assert_not_called()
        assert not AutoresearchTrainingRun.objects.for_team(self.team.pk).filter(pipeline=pipeline).exists()

    def test_validate_online_with_a_deleted_target_action_returns_400(self):
        pipeline = self._make_trained_pipeline()
        with patch(
            "products.autoresearch.backend.evaluation.online_validation.run_online_validation_for_pipeline",
            side_effect=ActionNotFound,
        ):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/validate_online/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("score_deleted", "score", "deleted"),
            ("score_no_steps", "score", "no_steps"),
            ("validate_deleted", "validate_online", "deleted"),
            ("validate_no_steps", "validate_online", "no_steps"),
        ]
    )
    def test_scoring_actions_refuse_a_stale_target_action(self, _name: str, path: str, staleness: str):
        action = create_action(team=self.team, name="Uploaded", steps_json=[{"event": "uploaded_file"}])
        pipeline = self._make_trained_pipeline()
        pipeline.target_definition = {"type": "action", "action_id": action.id}
        pipeline.save(update_fields=["target_definition"])
        if staleness == "deleted":
            update_action(action, deleted=True)
        else:
            update_action(action, steps_json=[])
        with (
            patch(f"{_FACADE}._start_inference_workflow") as mock_score,
            patch(
                "products.autoresearch.backend.evaluation.online_validation.run_online_validation_for_pipeline"
            ) as mock_validate,
        ):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/{path}/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        mock_score.assert_not_called()
        mock_validate.assert_not_called()

    def test_start_training_with_a_deleted_target_action_returns_400(self):
        action = create_action(team=self.team, name="Uploaded", steps_json=[{"event": "uploaded_file"}])
        pipeline = self._make_pipeline(
            target_event="Uploaded", target_definition={"type": "action", "action_id": action.id}
        )
        # The Action API soft-deletes, so the row stays behind.
        update_action(action, deleted=True)
        resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert not AutoresearchTrainingRun.objects.for_team(self.team.pk).filter(pipeline=pipeline).exists()

    def test_patch_writes_only_the_fields_it_carries(self):
        pipeline = self._make_pipeline(
            status=AutoresearchPipeline.Status.RUNNING, target_event="uploaded_file", horizon_days=30
        )
        with CaptureQueriesContext(connection) as queries:
            resp = self.client.patch(f"{self.base_url}/{pipeline.id}/", {"name": "Renamed"}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        updates = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith('UPDATE "autoresearch_autoresearchpipeline"')
        ]
        assert len(updates) == 1
        assert '"status"' not in updates[0].split(" WHERE ")[0]
        pipeline.refresh_from_db()
        assert (pipeline.name, pipeline.target_event, pipeline.horizon_days) == ("Renamed", "uploaded_file", 30)

    @parameterized.expand(
        [
            ("refresh", "refresh", status.HTTP_200_OK),
            ("search_hands_back_to_verdicts", "search", status.HTTP_200_OK),
            ("waiting_is_set_by_evidence_only", "waiting_for_outcomes", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_a_person_sets_the_research_mode(self, _name: str, research_mode: str, expected_status: int):
        pipeline = self._make_pipeline(status=AutoresearchPipeline.Status.RUNNING)
        pipeline.research_mode = AutoresearchPipeline.ResearchMode.NEEDS_ATTENTION
        pipeline.research_mode_source = AutoresearchPipeline.ResearchModeSource.AGENT
        pipeline.research_mode_reason = "The target event stopped arriving."
        pipeline.save()

        resp = self.client.patch(f"{self.base_url}/{pipeline.id}/", {"research_mode": research_mode}, format="json")

        assert resp.status_code == expected_status, resp.json()
        pipeline.refresh_from_db()
        if expected_status == status.HTTP_200_OK:
            body = resp.json()
            assert (body["research_mode"], body["research_mode_source"], body["research_mode_reason"]) == (
                research_mode,
                "person",
                None,
            )
            assert body["research_mode_changed_at"] is not None
            assert pipeline.research_mode == research_mode
        else:
            assert resp.json()["attr"] == "research_mode"
            assert pipeline.research_mode == AutoresearchPipeline.ResearchMode.NEEDS_ATTENTION

    @parameterized.expand(
        [
            ("live_run", AutoresearchPipeline.Status.RUNNING, True),
            ("paused", AutoresearchPipeline.Status.PAUSED, False),
        ]
    )
    def test_start_training_refused_returns_400(self, _name: str, start: AutoresearchPipeline.Status, live_run: bool):
        pipeline = self._make_pipeline(status=start)
        if live_run:
            AutoresearchTrainingRun.objects.create(
                pipeline=pipeline, status=AutoresearchTrainingRun.Status.RUNNING, iteration_budget=50
            )
        with patch("products.autoresearch.backend.training.runner.run_training") as mock_run_training:
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        mock_run_training.assert_not_called()

    @parameterized.expand([("limit_reached", 1), ("training_turned_off", 0)])
    def test_start_training_at_the_project_daily_cap_returns_429(self, _name: str, limit: int):
        other_pipeline = self._make_pipeline(name="Other pipeline")
        started_at = django_timezone.now() - timedelta(hours=3)
        AutoresearchTrainingRun.objects.create(
            pipeline=other_pipeline,
            status=AutoresearchTrainingRun.Status.COMPLETED,
            iteration_budget=5,
            task_id=uuid.uuid4(),
        )
        AutoresearchTrainingRun.objects.filter(pipeline=other_pipeline).update(created_at=started_at)
        pipeline = self._make_pipeline()
        with (
            patch(
                "products.autoresearch.backend.limits.posthoganalytics.get_feature_flag_payload",
                return_value={"default_team_config": {"max_training_runs_per_day": limit}},
            ),
            patch("products.autoresearch.backend.training.runner.run_training") as mock_run_training,
        ):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")

        assert resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS, resp.content
        body = resp.json()
        assert (body["used"], body["limit"]) == (1, limit)
        if limit:
            assert body["next_slot_at"] == (started_at + timedelta(hours=22)).isoformat().replace("+00:00", "Z")
        else:
            assert body["next_slot_at"] is None
        mock_run_training.assert_not_called()

    @parameterized.expand([("budget_used", None), ("training_turned_off", 0)])
    @time_machine.travel(datetime(2026, 11, 10, 12, tzinfo=UTC), tick=False)
    def test_start_training_at_the_monthly_budget_returns_429(self, _name: str, budget: int | None):
        other_pipeline = self._make_pipeline(name="Other pipeline")
        task_run_id = uuid.uuid4()
        AutoresearchTrainingRun.objects.create(
            pipeline=other_pipeline,
            status=AutoresearchTrainingRun.Status.RUNNING,
            iteration_budget=5,
            task_id=uuid.uuid4(),
            task_run_id=task_run_id,
            agent_runtime_adapter="claude",
        )
        pipeline = self._make_pipeline()
        payload = {"default_team_config": {"max_training_spend_usd_per_month": budget}} if budget is not None else None
        with (
            patch(
                "products.autoresearch.backend.limits.posthoganalytics.get_feature_flag_payload", return_value=payload
            ),
            fake_task_run_spend({task_run_id: (django_timezone.now(), 100_000_000, 250_000)}),
            patch("products.autoresearch.backend.training.runner.run_training") as mock_run_training,
        ):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")

        assert resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS, resp.content
        body = resp.json()
        assert {key: body[key] for key in ("code", "spent_usd", "limit_usd", "resets_at")} == {
            "code": "training_budget_reached",
            "spent_usd": 100.25,
            "limit_usd": 100 if budget is None else 0,
            "resets_at": "2026-12-01T00:00:00Z",
        }
        if budget is None:
            assert body["detail"] == (
                "This project has used $100.25 of its $100 monthly training budget. "
                "Training can start again on December 1 (UTC)."
            )
        mock_run_training.assert_not_called()

    def _make_live_pipelines(self, statuses: list[AutoresearchPipeline.Status]) -> None:
        for index, pipeline_status in enumerate(statuses):
            self._make_pipeline(name=f"Existing {index}", status=pipeline_status)

    def _live_cap_payload(self, override: str | None) -> dict | None:
        if override is None:
            return None
        team_id = str(self.team.pk) if override == "this_team" else str(self.team.pk + 1000)
        return {"default_team_config": {"max_live_pipelines": 3}, "team_configs": {team_id: {"max_live_pipelines": 4}}}

    _AT_DEFAULT_CAP = [
        AutoresearchPipeline.Status.BOOTSTRAPPING,
        AutoresearchPipeline.Status.RUNNING,
        AutoresearchPipeline.Status.CONVERGED,
    ]

    @parameterized.expand(
        [
            ("at_the_default_cap", _AT_DEFAULT_CAP, None, status.HTTP_400_BAD_REQUEST),
            (
                "draft_paused_and_archived_do_not_count",
                [
                    AutoresearchPipeline.Status.RUNNING,
                    AutoresearchPipeline.Status.CONVERGED,
                    AutoresearchPipeline.Status.DRAFT,
                    AutoresearchPipeline.Status.PAUSED,
                    AutoresearchPipeline.Status.ARCHIVED,
                ],
                None,
                status.HTTP_200_OK,
            ),
            ("team_override_allows_more", _AT_DEFAULT_CAP, "this_team", status.HTTP_200_OK),
            ("override_for_another_team_does_not_apply", _AT_DEFAULT_CAP, "other_team", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_resume_respects_the_live_pipeline_cap(
        self, _name: str, existing: list[AutoresearchPipeline.Status], override: str | None, expected: int
    ):
        self._make_live_pipelines(existing)
        pipeline = self._make_pipeline(status=AutoresearchPipeline.Status.PAUSED)
        with patch(
            "products.autoresearch.backend.limits.posthoganalytics.get_feature_flag_payload",
            return_value=self._live_cap_payload(override),
        ):
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/resume/")

        assert resp.status_code == expected, resp.content
        pipeline.refresh_from_db()
        if expected == status.HTTP_400_BAD_REQUEST:
            assert "limit of 3 active models" in resp.json()["detail"]
            assert pipeline.status == AutoresearchPipeline.Status.PAUSED
        else:
            assert pipeline.status == AutoresearchPipeline.Status.RUNNING

    @parameterized.expand(
        [
            ("first_run_of_a_draft_is_refused", AutoresearchPipeline.Status.DRAFT, status.HTTP_400_BAD_REQUEST),
            # A pipeline that is already live keeps training at the cap.
            ("retrain_of_a_live_pipeline", AutoresearchPipeline.Status.RUNNING, status.HTTP_200_OK),
        ]
    )
    def test_start_training_respects_the_live_pipeline_cap(
        self, _name: str, start: AutoresearchPipeline.Status, expected: int
    ):
        self._make_live_pipelines([AutoresearchPipeline.Status.RUNNING] * 3)
        pipeline = self._make_pipeline(status=start)

        def _fake_run_training(*, pipeline: AutoresearchPipeline, iteration_budget: int, **_: Any):
            return AutoresearchTrainingRun.objects.create(
                pipeline=pipeline, status=AutoresearchTrainingRun.Status.RUNNING, iteration_budget=iteration_budget
            )

        with patch(
            "products.autoresearch.backend.training.runner.run_training", side_effect=_fake_run_training
        ) as mock_run_training:
            resp = self.client.post(f"{self.base_url}/{pipeline.id}/train/")

        assert resp.status_code == expected, resp.content
        assert mock_run_training.called == (expected == status.HTTP_200_OK)

    @parameterized.expand([("three_live", 3), ("draft_with_an_open_external_run_holds_a_slot", 2)])
    def test_opening_an_external_run_on_a_draft_at_the_live_pipeline_cap_returns_400(self, _name: str, live: int):
        self._make_live_pipelines([AutoresearchPipeline.Status.RUNNING] * live)
        if live < 3:
            # Opened under the cap, still a draft, and live once the run promotes.
            other_draft = self._make_pipeline(name="Draft with an open run")
            AutoresearchTrainingRun.objects.create(
                pipeline=other_draft, status=AutoresearchTrainingRun.Status.RUNNING, iteration_budget=5
            )
        pipeline = self._make_pipeline()
        resp = self.client.post(f"{self.base_url}/{pipeline.id}/training_runs/", {}, format="json")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        assert not AutoresearchTrainingRun.objects.for_team(self.team.pk).filter(pipeline=pipeline).exists()

    @time_machine.travel(datetime(2026, 11, 10, 12, tzinfo=UTC), tick=False)
    def test_limits_report_usage_against_each_limit(self):
        live = self._make_pipeline(status=AutoresearchPipeline.Status.RUNNING)
        self._make_pipeline(status=AutoresearchPipeline.Status.DRAFT)
        self._make_pipeline(status=AutoresearchPipeline.Status.PAUSED)
        started_at = django_timezone.now() - timedelta(hours=3)
        task_run_id = uuid.uuid4()
        AutoresearchTrainingRun.objects.create(
            pipeline=live,
            status=AutoresearchTrainingRun.Status.COMPLETED,
            iteration_budget=5,
            task_id=uuid.uuid4(),
            task_run_id=task_run_id,
        )
        AutoresearchTrainingRun.objects.filter(pipeline=live).update(created_at=started_at)
        # An externally opened run does not use a sandbox, so it does not count.
        AutoresearchTrainingRun.objects.create(
            pipeline=live, status=AutoresearchTrainingRun.Status.COMPLETED, iteration_budget=5
        )
        with (
            patch(
                "products.autoresearch.backend.limits.posthoganalytics.get_feature_flag_payload",
                return_value={
                    "default_team_config": {"max_training_runs_per_day": 1, "max_live_pipelines": 2},
                    "team_configs": {str(self.team.pk): {"max_training_spend_usd_per_month": 40}},
                },
            ),
            fake_task_run_spend({task_run_id: (started_at, 12_500_000, 250_000)}),
        ):
            resp = self.client.get(f"{self.base_url}/limits/")

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json() == {
            "max_training_runs_per_day": 1,
            "training_runs_used": 1,
            "next_slot_at": (started_at + timedelta(hours=22)).isoformat().replace("+00:00", "Z"),
            "max_iterations_per_run": 10,
            "max_live_pipelines": 2,
            "live_pipelines": 1,
            "max_training_spend_usd_per_month": 40,
            "training_spend_ceiling_usd_per_month": 40,
            "training_spend_usd": 12.75,
            "training_spend_resets_at": "2026-12-01T00:00:00Z",
            "max_training_runs_per_day_source": "default",
            "max_iterations_per_run_source": "code",
            "max_live_pipelines_source": "default",
            "max_training_spend_usd_per_month_source": "project",
        }

    def _with_spend_ceiling(self, ceiling: int):
        return patch(
            "products.autoresearch.backend.limits.posthoganalytics.get_feature_flag_payload",
            return_value={"team_configs": {str(self.team.pk): {"max_training_spend_usd_per_month": ceiling}}},
        )

    def test_patching_the_training_budget_stores_it_and_logs_who_changed_it(self):
        with self._with_spend_ceiling(40):
            set_resp = self.client.patch(
                f"{self.base_url}/limits/", {"max_training_spend_usd_per_month": 25}, format="json"
            )
            cleared_resp = self.client.patch(
                f"{self.base_url}/limits/", {"max_training_spend_usd_per_month": None}, format="json"
            )

        assert set_resp.status_code == status.HTTP_200_OK, set_resp.content
        assert set_resp.json()["max_training_spend_usd_per_month"] == 25
        assert set_resp.json()["max_training_spend_usd_per_month_source"] == "project_setting"
        assert cleared_resp.json()["max_training_spend_usd_per_month"] == 40
        assert cleared_resp.json()["max_training_spend_usd_per_month_source"] == "project"
        logged = [
            (row.activity, row.user_id, [(c["field"], c["before"], c["after"]) for c in (row.detail or {})["changes"]])
            for row in ActivityLog.objects.filter(team_id=self.team.pk, scope="AutoresearchProjectSettings").order_by(
                "created_at"
            )
        ]
        assert logged == [
            ("created", self.user.pk, [("max_training_spend_usd_per_month", None, 25)]),
            ("updated", self.user.pk, [("max_training_spend_usd_per_month", 25, None)]),
        ]

    @parameterized.expand(
        [
            ("above_the_ceiling", {"max_training_spend_usd_per_month": 41}, "max_training_spend_usd_per_month", "$40"),
            (
                "a_staff_only_limit",
                {"max_training_spend_usd_per_month": 10, "max_training_runs_per_day": 50},
                "max_training_runs_per_day",
                "Only staff",
            ),
        ]
    )
    def test_patching_limits_refuses_what_a_project_cannot_set(
        self, _name: str, body: dict, error_attr: str, error_text: str
    ):
        with self._with_spend_ceiling(40):
            resp = self.client.patch(f"{self.base_url}/limits/", body, format="json")

        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        assert resp.json()["attr"] == error_attr
        assert error_text in resp.json()["detail"]
        assert not AutoresearchProjectSettings.objects.for_team(self.team.pk).exists()

    @parameterized.expand(
        [("training_agent", Task.OriginProduct.AUTORESEARCH), ("user_driven", Task.OriginProduct.POSTHOG_AI)]
    )
    def test_no_sandbox_can_change_the_training_budget(self, _name: str, origin_product: str):
        sandbox, token = self._as_sandbox_task(self._sandbox_task_id(origin_product))
        with sandbox, token, self._with_spend_ceiling(40):
            resp = self.client.patch(
                f"{self.base_url}/limits/", {"max_training_spend_usd_per_month": 40}, format="json"
            )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert not AutoresearchProjectSettings.objects.for_team(self.team.pk).exists()

    # ──────────────────────────────────── update restrictions ─────────────────────────────────────

    def _make_trained_pipeline(self) -> AutoresearchPipeline:
        pipeline = self._make_pipeline()
        AutoresearchModel.objects.create(
            pipeline=pipeline,
            role=AutoresearchModel.Role.CHAMPION,
            model_recipe={"stub": True},
            recipe_hash="abc123",
        )
        return pipeline

    @parameterized.expand(
        [
            ("target_event", {"target_event": "other_event"}),
            ("horizon_days", {"horizon_days": 30}),
            ("training_lookback_days", {"training_lookback_days": 90}),
            ("training_population", {"training_population": {"kind": "ever_performed_event"}}),
            ("inference_population", {"inference_population": {"kind": "ever_performed_event"}}),
        ]
    )
    def test_model_defining_fields_frozen_after_training(self, field: str, payload: dict):
        pipeline = self._make_trained_pipeline()
        resp = self.client.patch(f"{self.base_url}/{pipeline.id}/", payload, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        pipeline.refresh_from_db()
        assert getattr(pipeline, field) != payload[field]

    def test_metadata_editable_after_training(self):
        pipeline = self._make_trained_pipeline()
        resp = self.client.patch(
            f"{self.base_url}/{pipeline.id}/",
            {
                "name": "Renamed",
                "cadence_days": 3,
                "iterations_per_run": 8,
                "research_interval_days": None,
                "agent_model": "gpt-6.1-sol",
                "agent_reasoning_effort": "high",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert resp.json()["next_research_at"] is None
        assert (resp.json()["effective_agent_model"], resp.json()["effective_agent_reasoning_effort"]) == (
            "gpt-6.1-sol",
            "high",
        )
        pipeline.refresh_from_db()
        assert pipeline.name == "Renamed"
        assert pipeline.cadence_days == 3
        assert pipeline.iterations_per_run == 8
        assert pipeline.research_interval_days is None
        assert (pipeline.agent_model, pipeline.agent_reasoning_effort) == ("gpt-6.1-sol", "high")

    @parameterized.expand(
        [
            ("unknown_model", {}, {"agent_model": "not-a-model"}, "agent_model"),
            (
                "effort_the_model_lacks",
                {},
                {"agent_model": "gpt-5.5", "agent_reasoning_effort": "max"},
                "agent_reasoning_effort",
            ),
            ("unknown_effort_on_the_default_model", {}, {"agent_reasoning_effort": "turbo"}, "agent_reasoning_effort"),
            (
                "effort_against_the_stored_model",
                {"agent_model": "gpt-5.5"},
                {"agent_reasoning_effort": "max"},
                "agent_reasoning_effort",
            ),
            (
                "clearing_the_model",
                {"agent_model": "gpt-5.5", "agent_reasoning_effort": "high"},
                {"agent_model": None},
                None,
            ),
        ]
    )
    def test_agent_model_settings_are_validated(
        self, _name: str, stored: dict, payload: dict, rejected_field: str | None
    ):
        pipeline = self._make_pipeline(**stored)
        resp = self.client.patch(f"{self.base_url}/{pipeline.id}/", payload, format="json")
        if rejected_field is None:
            assert resp.status_code == status.HTTP_200_OK, resp.json()
            assert (resp.json()["effective_agent_model"], resp.json()["effective_agent_reasoning_effort"]) == (
                "claude-opus-5-5",
                "high",
            )
            return
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.json()["attr"] == rejected_field
        pipeline.refresh_from_db()
        assert (pipeline.agent_model, pipeline.agent_reasoning_effort) == (
            stored.get("agent_model"),
            stored.get("agent_reasoning_effort"),
        )

    def test_resubmitting_unchanged_target_after_training_is_allowed(self):
        pipeline = self._make_trained_pipeline()
        resp = self.client.patch(f"{self.base_url}/{pipeline.id}/", {"target_event": "$pageview"}, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.json()

    @parameterized.expand([("archived",), ("unknown",)])
    def test_update_of_missing_pipeline_returns_404(self, case: str):
        if case == "archived":
            pipeline_id = self._make_pipeline(status=AutoresearchPipeline.Status.ARCHIVED).id
        else:
            pipeline_id = uuid.uuid4()
        resp = self.client.patch(f"{self.base_url}/{pipeline_id}/", {"name": "Renamed"}, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_model_defining_fields_are_rechecked_against_models_under_the_lock(self):
        pipeline = self._make_trained_pipeline()
        # The serializer read happened before the first run finished and created the model.
        with patch(
            "products.autoresearch.backend.presentation.views.serializers.api.pipeline_has_models", return_value=False
        ):
            resp = self.client.patch(f"{self.base_url}/{pipeline.id}/", {"horizon_days": 30}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        pipeline.refresh_from_db()
        assert pipeline.horizon_days == 7

    @parameterized.expand(
        [
            ("target_changed", {"horizon_days": 30}, status.HTTP_400_BAD_REQUEST),
            ("target_resubmitted", {"target_event": "$pageview"}, status.HTTP_200_OK),
            ("metadata", {"name": "Renamed"}, status.HTTP_200_OK),
        ]
    )
    def test_model_defining_fields_frozen_while_the_first_run_is_live(self, _name: str, payload: dict, expected: int):
        pipeline = self._make_pipeline()
        AutoresearchTrainingRun.objects.create(
            pipeline=pipeline, status=AutoresearchTrainingRun.Status.RUNNING, iteration_budget=50
        )
        resp = self.client.patch(f"{self.base_url}/{pipeline.id}/", payload, format="json")
        assert resp.status_code == expected
        pipeline.refresh_from_db()
        assert pipeline.horizon_days == 7

    def test_target_editable_before_any_model_is_trained(self):
        pipeline = self._make_pipeline()
        resp = self.client.patch(f"{self.base_url}/{pipeline.id}/", {"horizon_days": 30}, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        pipeline.refresh_from_db()
        assert pipeline.horizon_days == 30

    # ─────────────────────────────── output_person_property guards ────────────────────────────────

    def test_output_person_property_collision_rejected(self):
        self._make_pipeline(name="First", output_person_property="predicted_p_signup_7d")
        resp = self.client.post(
            f"{self.base_url}/",
            {"name": "Second", "target_event": "other_event", "output_person_property": "predicted_p_signup_7d"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.json()["attr"] == "output_person_property"

    def test_derived_output_person_property_collision_rejected(self):
        self._make_pipeline(name="First", output_person_property="predicted_p_signup_14d")
        # Same target + horizon derives the same property name.
        resp = self.client.post(
            f"{self.base_url}/",
            {"name": "Second", "target_event": "$signup", "horizon_days": 14},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_oversized_action_name_target_rejected(self):
        action = create_action(team=self.team, name="x" * 300, steps_json=[{"event": "uploaded_file"}])
        resp = self.client.post(
            f"{self.base_url}/",
            {"name": "Oversized", "target_definition": {"type": "action", "action_id": action.id}},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    # ─────────────────────────────────── nested resources ─────────────────────────────────────────

    def test_list_models_for_pipeline(self):
        pipeline = self._make_pipeline()
        training_run = AutoresearchTrainingRun.objects.create(pipeline=pipeline, status="completed")
        AutoresearchModel.objects.create(
            pipeline=pipeline,
            role=AutoresearchModel.Role.CHAMPION,
            model_recipe={"stub": True},
            recipe_hash="abc123",
            holdout_score=0.7,
            source_training_run=training_run,
        )
        resp = self.client.get(f"{self.base_url}/{pipeline.id}/models/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["count"] == 1
        assert resp.json()["results"][0]["role"] == "champion"
        assert resp.json()["results"][0]["in_shadow_set"] is True
        # The agent brief tells agents to look up a champion's bundle via source_training_run.
        assert resp.json()["results"][0]["source_training_run"] == str(training_run.id)

    def test_list_training_runs_for_pipeline(self):
        pipeline = self._make_pipeline()
        run = AutoresearchTrainingRun.objects.create(pipeline=pipeline, status="completed", iteration_count=1)
        AutoresearchIteration.objects.create(
            pipeline=pipeline,
            training_run=run,
            iteration_number=0,
            recipe_hash="abc",
            recipe_snapshot={"feature_sql": "SELECT 1"},
            model_spec={"model_class": "m"},
            status="kept",
        )
        resp = self.client.get(f"{self.base_url}/{pipeline.id}/training_runs/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["count"] == 1
        # The list carries the trail without recipes; history is where a recipe is read back.
        trail_entry = resp.json()["results"][0]["iterations"][0]
        assert trail_entry["model_spec"] == {"model_class": "m"}
        assert "recipe_snapshot" not in trail_entry

    def test_list_runs_for_pipeline(self):
        pipeline = self._make_pipeline()
        model = AutoresearchModel.objects.create(
            pipeline=pipeline,
            role=AutoresearchModel.Role.CHAMPION,
            model_recipe={"stub": True},
            recipe_hash="def456",
            holdout_score=0.6,
        )
        AutoresearchRun.objects.create(pipeline=pipeline, model=model, status="completed", rows_scored=100)
        AutoresearchRun.objects.create(
            pipeline=pipeline,
            model=model,
            status="completed",
            rows_scored=50,
            metrics={
                "coverage": {
                    "population": 80,
                    "with_score": 0,
                    "never_scored": 80,
                    "age_days_avg": None,
                    "age_days_p50": None,
                    "age_days_p90": None,
                    "age_days_max": None,
                    "lookback_days": 30,
                }
            },
        )
        resp = self.client.get(f"{self.base_url}/{pipeline.id}/runs/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["count"] == 2
        assert sorted(
            (run["rows_scored"], (run["coverage"] or {}).get("never_scored")) for run in resp.json()["results"]
        ) == [
            (50, 80),
            (100, None),
        ]

    def test_online_performance_keeps_an_archived_former_champion(self):
        pipeline = self._make_pipeline()
        former = AutoresearchModel.objects.create(
            pipeline=pipeline, role=AutoresearchModel.Role.ARCHIVED, model_recipe={}, recipe_hash="old"
        )
        champion = AutoresearchModel.objects.create(
            pipeline=pipeline, role=AutoresearchModel.Role.CHAMPION, model_recipe={}, recipe_hash="new"
        )
        now = django_timezone.now()

        def validation(prediction_date: str, per_model: dict, *, completed_minutes_ago: int, run_status="completed"):
            return AutoresearchRun.objects.create(
                pipeline=pipeline,
                run_type=AutoresearchRun.RunType.VALIDATION,
                status=run_status,
                completed_at=now - timedelta(minutes=completed_minutes_ago),
                metrics={"prediction_date": prediction_date, "horizon_days": 7, "per_model": per_model},
            )

        def metrics(role: str, auc: float) -> dict:
            return {"emitted_role": role, "model_role": role, "n_scored": 10, "n_positive": 2, "realized_auc": auc}

        validation("2026-09-01", {str(former.pk): metrics("champion", 0.6)}, completed_minutes_ago=30)
        populated = {
            **metrics("champion", 0.7),
            "mean_p_y": 0.4,
            "realized_auc_ci_low": 0.65,
            "realized_auc_ci_high": 0.75,
            "calibration_bins": [{"n": 10, "mean_p_y": 0.4, "positive_rate": 0.2}],
            "average_precision": 0.5,
            "confusion": {
                cutoff: {"tp": 1, "fp": 0, "fn": 1, "tn": 8, "n_flagged": 1, "precision": 1.0, "recall": 0.5}
                for cutoff in ("top_10", "top_20", "likely")
            },
        }
        latest = validation("2026-09-01", {str(former.pk): populated}, completed_minutes_ago=20)
        validation(
            "2026-09-02", {str(champion.pk): metrics("champion", 0.9)}, completed_minutes_ago=5, run_status="failed"
        )
        validation("2026-09-03", {str(champion.pk): metrics("champion", 0.8)}, completed_minutes_ago=10)

        resp = self.client.get(f"{self.base_url}/{pipeline.id}/online_performance/")

        assert resp.status_code == status.HTTP_200_OK
        rows = resp.json()["rows"]
        assert [(r["prediction_date"], r["model_id"], r["realized_auc"]) for r in rows] == [
            ("2026-09-03", str(champion.pk), 0.8),
            ("2026-09-01", str(former.pk), 0.7),
        ]
        assert rows[1]["validation_run_id"] == str(latest.pk)
        assert (rows[1]["emitted_role"], rows[1]["current_role"]) == ("champion", "archived")
        assert rows[1]["weekday"] == 2
        assert (rows[1]["mean_p_y"], rows[1]["realized_auc_ci_low"], rows[1]["realized_auc_ci_high"]) == (
            0.4,
            0.65,
            0.75,
        )
        assert rows[1]["calibration_bins"] == [{"n": 10, "mean_p_y": 0.4, "positive_rate": 0.2}]
        assert rows[1]["average_precision"] == 0.5
        assert rows[1]["confusion"]["likely"] == {
            "tp": 1,
            "fp": 0,
            "fn": 1,
            "tn": 8,
            "n_flagged": 1,
            "precision": 1.0,
            "recall": 0.5,
        }
        assert rows[1]["likely_threshold"] == 0.6
        assert rows[0]["realized_auc_ci_low"] is None and rows[0]["calibration_bins"] is None
        assert rows[0]["average_precision"] is None and rows[0]["confusion"] is None
        assert rows[0]["likely_threshold"] is None
        assert resp.json()["segment_thresholds"] == {
            "likely_threshold": 0.6,
            "possible_threshold": 0.2,
            "likely_lift": 3.0,
            "base_rate": None,
            "base_rate_dates": 2,
            "base_rate_source": "fixed",
            "champion_mean_p_y": None,
            "champion_base_rate": None,
            "scores_miscalibrated": False,
        }

        limited = self.client.get(f"{self.base_url}/{pipeline.id}/online_performance/?limit=1").json()["rows"]
        assert [r["prediction_date"] for r in limited] == ["2026-09-03"]

    def test_models_not_leaked_across_pipelines(self):
        pipeline_a = self._make_pipeline(name="Pipeline A")
        pipeline_b = self._make_pipeline(name="Pipeline B")
        AutoresearchModel.objects.create(
            pipeline=pipeline_a,
            role=AutoresearchModel.Role.CHAMPION,
            model_recipe={"stub": True},
            recipe_hash="aaa",
            holdout_score=0.7,
        )
        resp = self.client.get(f"{self.base_url}/{pipeline_b.id}/models/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["count"] == 0

    @parameterized.expand(["models", "runs", "training_runs"])
    def test_nested_retrieve_is_scoped_to_the_parent_pipeline(self, resource: str):
        pipeline_a = self._make_pipeline(name="Pipeline A")
        pipeline_b = self._make_pipeline(name="Pipeline B")
        training_run = AutoresearchTrainingRun.objects.create(pipeline=pipeline_a, status="completed")
        model = AutoresearchModel.objects.create(
            pipeline=pipeline_a,
            role=AutoresearchModel.Role.CHAMPION,
            model_recipe={"stub": True},
            recipe_hash="aaa",
            holdout_score=0.7,
            source_training_run=training_run,
        )
        run = AutoresearchRun.objects.create(pipeline=pipeline_a, model=model, status="completed", rows_scored=1)
        row_id = {"models": model.id, "runs": run.id, "training_runs": training_run.id}[resource]

        resp = self.client.get(f"{self.base_url}/{pipeline_b.id}/{resource}/{row_id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        resp = self.client.get(f"{self.base_url}/{pipeline_a.id}/{resource}/not-a-uuid/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        resp = self.client.get(f"{self.base_url}/{pipeline_a.id}/{resource}/{row_id}/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["id"] == str(row_id)

    # ──────────────────────────────────────────── templates ────────────────────────────────────────────

    def test_list_templates_returns_every_template(self):
        resp = self.client.get(f"{self.base_url}/templates/")
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert {t["key"] for t in data} == set(TEMPLATES)
        for field in (
            "key",
            "display_name",
            "description",
            "default_horizon_days",
            "requires_user_event",
            "requires_activity_resolution",
            "notes",
        ):
            assert field in data[0]

    @patch(
        "products.autoresearch.backend.dataset.templates.resolve_activity_event",
        return_value=("$pageview", ["$screen"]),
    )
    def test_resolve_template_runs_as_the_request_user(self, resolve_activity: MagicMock):
        resp = self.client.post(
            f"{self.base_url}/resolve-template/",
            {"template_key": "likely_active_soon"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["target_event"] == "$pageview"
        assert data["horizon_days"] == 7
        assert data["activity_event_alternatives"] == ["$screen"]
        assert data["training_lookback_days"] == 180
        for field in ("training_population", "inference_population", "output_person_property", "suggested_name"):
            assert field in data
        assert resolve_activity.call_args.kwargs["user"] == self.user

    @patch(
        "products.autoresearch.backend.dataset.templates.resolve_activity_event",
        return_value=("$pageview", []),
    )
    def test_resolve_template_horizon_override(self, _mock: MagicMock):
        resp = self.client.post(
            f"{self.base_url}/resolve-template/",
            {"template_key": "likely_active_soon", "horizon_days": 30},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["horizon_days"] == 30

    def test_resolve_template_feature_adoption_uses_the_supplied_event(self):
        resp = self.client.post(
            f"{self.base_url}/resolve-template/",
            {"template_key": "feature_adoption", "target_event": "feature_clicked"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["target_event"] == "feature_clicked"

    @parameterized.expand(
        [
            ("missing_required_target_event", {"template_key": "feature_adoption"}),
            ("unknown_template_key", {"template_key": "not_a_real_template"}),
            ("own_prediction_event", {"template_key": "feature_adoption", "target_event": "autoresearch_prediction"}),
            ("unsafe_target_event", {"template_key": "repeat_key_behavior", "target_event": "signup`whoami`"}),
        ]
    )
    def test_resolve_template_rejects(self, _name: str, body: dict):
        resp = self.client.post(f"{self.base_url}/resolve-template/", body, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


class TestValidationWarningSerializer(SimpleTestCase):
    def test_help_text_names_every_code_the_validator_emits(self) -> None:
        help_text = str(ValidationWarningSerializer().fields["code"].help_text)
        assert all(f"'{code}'" in help_text for code in VALIDATION_WARNING_CODES)


class TestAutoresearchSuggestionAPI(TeamScopedTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.base_url = f"/api/projects/{self.team.pk}/autoresearch"
        self._flag_patcher = patch(
            "products.autoresearch.backend.access.posthoganalytics.feature_enabled",
            return_value=True,
        )
        self._flag_patcher.start()
        self.addCleanup(self._flag_patcher.stop)

    def _make_pipeline(self, **kwargs) -> AutoresearchPipeline:
        defaults = {
            "team": self.team,
            "created_by": self.user,
            "name": "Test Pipeline",
            "target_event": "$pageview",
            "horizon_days": 7,
            "iteration_budget": 50,
            "iteration_budget_remaining": 50,
        }
        defaults.update(kwargs)
        return AutoresearchPipeline.objects.create(**defaults)

    def _suggestions_url(self, pipeline_id: object) -> str:
        return f"{self.base_url}/{pipeline_id}/suggestions/"

    # ──────────────────────────────────────────── create ──────────────────────────────────────────

    def test_create_suggestion(self):
        pipeline = self._make_pipeline()
        resp = self.client.post(
            self._suggestions_url(pipeline.id),
            {"prompt": "try a gradient boosting model", "priority": "consider"},
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED
        data = resp.json()
        assert data["prompt"] == "try a gradient boosting model"
        assert data["priority"] == "consider"
        assert data["status"] == "queued"
        assert data["source"] == "user"
        assert AutoresearchSuggestion.objects.filter(pipeline=pipeline).count() == 1

    def test_create_suggestion_try_next_priority(self):
        pipeline = self._make_pipeline()
        resp = self.client.post(
            self._suggestions_url(pipeline.id),
            {"prompt": "remove recency features", "priority": "try_next"},
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.json()["priority"] == "try_next"

    def test_create_suggestion_default_priority_is_consider(self):
        pipeline = self._make_pipeline()
        resp = self.client.post(
            self._suggestions_url(pipeline.id),
            {"prompt": "try a different model"},
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.json()["priority"] == "consider"

    def test_create_suggestion_archived_pipeline_returns_400(self):
        pipeline = self._make_pipeline(status=AutoresearchPipeline.Status.ARCHIVED)
        # Archived pipelines are excluded from the queryset; suggestions endpoint
        # does its own lookup and returns 400 (not 404) so the error is clear.
        resp = self.client.post(
            self._suggestions_url(pipeline.id),
            {"prompt": "try XGBoost"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_suggestion_on_a_missing_pipeline_returns_404(self):
        resp = self.client.post(self._suggestions_url(uuid.uuid4()), {"prompt": "try XGBoost"}, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_create_suggestion_missing_prompt_returns_400(self):
        pipeline = self._make_pipeline()
        resp = self.client.post(self._suggestions_url(pipeline.id), {}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    # ──────────────────────────────────────────── list ────────────────────────────────────────────

    def test_list_suggestions(self):
        pipeline = self._make_pipeline()
        AutoresearchSuggestion.objects.create(
            pipeline=pipeline,
            created_by=self.user,
            prompt="first suggestion",
            priority=AutoresearchSuggestion.Priority.CONSIDER,
            source=AutoresearchSuggestion.Source.USER,
        )
        AutoresearchSuggestion.objects.create(
            pipeline=pipeline,
            created_by=self.user,
            prompt="second suggestion",
            priority=AutoresearchSuggestion.Priority.TRY_NEXT,
            source=AutoresearchSuggestion.Source.USER,
        )
        resp = self.client.get(self._suggestions_url(pipeline.id))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["count"] == 2

    def test_suggestions_not_leaked_across_pipelines(self):
        pipeline_a = self._make_pipeline(name="Pipeline A")
        pipeline_b = self._make_pipeline(name="Pipeline B")
        AutoresearchSuggestion.objects.create(
            pipeline=pipeline_a,
            created_by=self.user,
            prompt="only for A",
            source=AutoresearchSuggestion.Source.USER,
        )
        resp = self.client.get(self._suggestions_url(pipeline_b.id))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["count"] == 0

    # ──────────────────────────────────────────── retrieve ────────────────────────────────────────

    def test_retrieve_suggestion(self):
        pipeline = self._make_pipeline()
        suggestion = AutoresearchSuggestion.objects.create(
            pipeline=pipeline,
            created_by=self.user,
            prompt="use day-of-week features",
            priority=AutoresearchSuggestion.Priority.TRY_NEXT,
            status=AutoresearchSuggestion.Status.QUEUED,
            source=AutoresearchSuggestion.Source.USER,
        )
        resp = self.client.get(f"{self._suggestions_url(pipeline.id)}{suggestion.id}/")
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["id"] == str(suggestion.id)
        assert data["prompt"] == "use day-of-week features"
        assert data["status"] == "queued"

    def test_retrieve_suggestion_wrong_pipeline_returns_404(self):
        pipeline_a = self._make_pipeline(name="Pipeline A")
        pipeline_b = self._make_pipeline(name="Pipeline B")
        suggestion = AutoresearchSuggestion.objects.create(
            pipeline=pipeline_a,
            created_by=self.user,
            prompt="belongs to A",
            source=AutoresearchSuggestion.Source.USER,
        )
        resp = self.client.get(f"{self._suggestions_url(pipeline_b.id)}{suggestion.id}/")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    # ──────────────────────────────────────────── respond ─────────────────────────────────────────

    def _make_suggestion(self, pipeline: AutoresearchPipeline, status_value: str = "queued") -> AutoresearchSuggestion:
        return AutoresearchSuggestion.objects.create(
            pipeline=pipeline,
            created_by=self.user,
            prompt="try a calibrated logistic regression",
            priority=AutoresearchSuggestion.Priority.TRY_NEXT,
            source=AutoresearchSuggestion.Source.USER,
            status=status_value,
        )

    def _link_iteration(self, suggestion: AutoresearchSuggestion) -> AutoresearchIteration:
        run = AutoresearchTrainingRun.objects.create(pipeline=suggestion.pipeline, status="running")
        return AutoresearchIteration.objects.create(
            pipeline=suggestion.pipeline,
            training_run=run,
            parent_suggestion=suggestion,
            iteration_number=0,
            recipe_hash="abc",
            recipe_snapshot={"feature_sql": "SELECT 1"},
            model_spec={"model_class": "m"},
            status="kept",
        )

    def _respond(self, suggestion: AutoresearchSuggestion, body: dict):
        return self.client.post(
            f"{self._suggestions_url(suggestion.pipeline_id)}{suggestion.id}/respond/", body, format="json"
        )

    def test_respond_sets_status_and_agent_response(self):
        pipeline = self._make_pipeline()
        suggestion = self._make_suggestion(pipeline)
        iteration = self._link_iteration(suggestion)
        resp = self._respond(
            suggestion, {"status": "acted_on", "agent_response": "Spawned iter 2 with LR + calibration."}
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        data = resp.json()
        assert data["status"] == "acted_on"
        assert data["agent_response"] == "Spawned iter 2 with LR + calibration."
        assert data["linked_iteration_ids"] == [str(iteration.id)]
        suggestion.refresh_from_db()
        assert suggestion.status == "acted_on"

    def test_respond_acted_on_needs_a_linked_iteration(self):
        suggestion = self._make_suggestion(self._make_pipeline())
        resp = self._respond(suggestion, {"status": "acted_on", "agent_response": "done"})
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "parent_suggestion" in str(resp.json())

    @parameterized.expand(
        [
            ("acted_on_back_to_picked_up", "acted_on", "picked_up"),
            ("acted_on_to_dismissed", "acted_on", "dismissed"),
            ("dismissed_back_to_picked_up", "dismissed", "picked_up"),
        ]
    )
    def test_respond_refuses_a_backward_transition(self, _name: str, current: str, requested: str):
        suggestion = self._make_suggestion(self._make_pipeline(), status_value=current)
        resp = self._respond(suggestion, {"status": requested, "agent_response": "changed my mind"})
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        suggestion.refresh_from_db()
        assert suggestion.status == current

    def test_respond_same_status_updates_the_note_and_blank_clears_it(self):
        suggestion = self._make_suggestion(self._make_pipeline())
        assert self._respond(suggestion, {"status": "picked_up", "agent_response": "first"}).status_code == 200
        resp = self._respond(suggestion, {"status": "picked_up"})
        assert resp.json()["agent_response"] == "first"
        resp = self._respond(suggestion, {"status": "picked_up", "agent_response": ""})
        assert resp.json()["agent_response"] == ""

    def test_respond_dismissed_without_a_reason_returns_400(self):
        suggestion = self._make_suggestion(self._make_pipeline())
        resp = self._respond(suggestion, {"status": "dismissed"})
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "agent_response" in str(resp.json())
        # A reason recorded earlier satisfies a repeated dismissal that omits the note.
        assert self._respond(suggestion, {"status": "dismissed", "agent_response": "dead end"}).status_code == 200
        resp = self._respond(suggestion, {"status": "dismissed"})
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["agent_response"] == "dead end"

    def test_respond_after_pipeline_archived_returns_400(self):
        pipeline = self._make_pipeline()
        suggestion = self._make_suggestion(pipeline)
        pipeline.status = AutoresearchPipeline.Status.ARCHIVED
        pipeline.save(update_fields=["status"])
        resp = self._respond(suggestion, {"status": "picked_up"})
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "archived" in str(resp.json())

    @parameterized.expand([("retrieve",), ("respond",)])
    def test_non_uuid_suggestion_id_returns_404(self, action: str):
        pipeline = self._make_pipeline()
        url = f"{self._suggestions_url(pipeline.id)}not-a-uuid/"
        if action == "retrieve":
            resp = self.client.get(url)
        else:
            resp = self.client.post(f"{url}respond/", {"status": "picked_up"}, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_list_reads_linked_iterations_in_one_query(self):
        pipeline = self._make_pipeline()
        for _ in range(3):
            self._link_iteration(self._make_suggestion(pipeline))
        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(self._suggestions_url(pipeline.id))
        assert resp.status_code == status.HTTP_200_OK
        assert all(len(row["linked_iteration_ids"]) == 1 for row in resp.json()["results"])
        assert sum("autoresearchiteration" in q["sql"].lower() for q in queries.captured_queries) == 1

    def test_agent_authored_suggestion_has_no_creator(self):
        pipeline = self._make_pipeline()
        suggestion = AutoresearchSuggestion.objects.create(
            pipeline=pipeline, prompt="from the agent", source=AutoresearchSuggestion.Source.AGENT
        )
        resp = self.client.get(f"{self._suggestions_url(pipeline.id)}{suggestion.id}/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["created_by"] is None

    def test_respond_dismissed(self):
        pipeline = self._make_pipeline()
        suggestion = self._make_suggestion(pipeline)
        resp = self.client.post(
            f"{self._suggestions_url(pipeline.id)}{suggestion.id}/respond/",
            {"status": "dismissed", "agent_response": "Already a dead-end in a prior run."},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["status"] == "dismissed"

    def test_respond_invalid_status_returns_400(self):
        pipeline = self._make_pipeline()
        suggestion = self._make_suggestion(pipeline)
        resp = self.client.post(
            f"{self._suggestions_url(pipeline.id)}{suggestion.id}/respond/",
            {"status": "queued"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_respond_wrong_pipeline_returns_404(self):
        pipeline_a = self._make_pipeline(name="Pipeline A")
        pipeline_b = self._make_pipeline(name="Pipeline B")
        suggestion = self._make_suggestion(pipeline_a)
        resp = self.client.post(
            f"{self._suggestions_url(pipeline_b.id)}{suggestion.id}/respond/",
            {"status": "acted_on"},
            format="json",
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND


class _InMemoryStorage:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    def write(self, key, content, extras=None, bucket=None) -> None:
        self.store[key] = content if isinstance(content, bytes) else content.encode("utf-8")

    def read_bytes(self, key, bucket=None, *, missing_ok: bool = False):
        if key in self.store:
            return self.store[key]
        if missing_ok:
            return None
        raise FileNotFoundError(key)

    def delete(self, key, bucket=None) -> None:
        self.store.pop(key, None)

    def list_objects(self, prefix):
        keys = [k for k in self.store if k.startswith(prefix)]
        return keys or None


class TestAutoresearchArtifactAPI(TeamScopedTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.base_url = f"/api/projects/{self.team.pk}/autoresearch"
        self._flag_patcher = patch(
            "products.autoresearch.backend.access.posthoganalytics.feature_enabled",
            return_value=True,
        )
        self._flag_patcher.start()
        self.addCleanup(self._flag_patcher.stop)

        self._storage_patcher = patch(
            "products.autoresearch.backend.training.artifacts.object_storage",
            _InMemoryStorage(),
        )
        self._storage_patcher.start()
        self.addCleanup(self._storage_patcher.stop)

        self.pipeline = AutoresearchPipeline.objects.create(
            team=self.team,
            created_by=self.user,
            name="Artifacts Pipeline",
            target_event="$pageview",
            horizon_days=7,
        )
        self.training_run = AutoresearchTrainingRun.objects.create(
            pipeline=self.pipeline, status="running", iteration_count=0
        )

    def _artifacts_url(self, suffix: str = "") -> str:
        return f"{self.base_url}/{self.pipeline.id}/training_runs/{self.training_run.id}/artifacts{suffix}"

    def _upload(self, path: str, body: bytes):
        return self.client.post(
            self._artifacts_url("/upload"),
            {"path": path, "content_base64": base64.b64encode(body).decode("ascii")},
            format="json",
        )

    def test_upload_then_get_roundtrip(self):
        with CaptureQueriesContext(connection) as queries:
            resp = self._upload("train.py", b"print('train')")
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        # The write happens under the run row lock completion takes, so it cannot land on a frozen bundle.
        assert any("FOR UPDATE" in q["sql"] for q in queries.captured_queries)
        assert resp.json()["path"] == "train.py"
        assert resp.json()["size_bytes"] == 14

        resp = self.client.post(self._artifacts_url("/get"), {"path": "train.py"}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        assert base64.b64decode(resp.json()["content_base64"]) == b"print('train')"

    def test_list_artifacts(self):
        self._upload("train.py", b"a")
        self._upload("predict.py", b"b")
        resp = self.client.get(self._artifacts_url())
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["count"] == 2
        assert sorted(data["paths"]) == ["predict.py", "train.py"]

    def test_delete_artifact(self):
        self._upload("train.py", b"a")
        resp = self.client.post(self._artifacts_url("/delete"), {"path": "train.py"}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["deleted"] is True
        resp = self.client.post(self._artifacts_url("/delete"), {"path": "train.py"}, format="json")
        assert resp.json()["deleted"] is False

    def test_bundle_frozen_once_run_is_no_longer_running(self):
        self._upload("train.py", b"print('train')")
        self.training_run.status = AutoresearchTrainingRun.Status.COMPLETED
        self.training_run.save(update_fields=["status"])

        resp = self._upload("predict.py", b"print('predict')")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        resp = self.client.post(self._artifacts_url("/delete"), {"path": "train.py"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        # Reads stay open — inference and future runs still consume the frozen bundle.
        resp = self.client.post(self._artifacts_url("/get"), {"path": "train.py"}, format="json")
        assert resp.status_code == status.HTTP_200_OK

    def test_features_sql_must_be_runnable(self):
        runnable = b"SELECT a.person_id AS distinct_id, count() AS c FROM {anchors} a GROUP BY a.person_id"
        resp = self._upload("features.sql", runnable + b" LIMIT 10")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "LIMIT" in str(resp.json())
        assert self._upload("features.sql", runnable).status_code == status.HTTP_201_CREATED

    def test_model_pkl_cannot_be_uploaded(self):
        resp = self._upload("model.pkl", b"\x80\x04")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "model.pkl" in str(resp.json())

    @patch("products.autoresearch.backend.facade.api.MAX_BUNDLE_FILES", 2)
    def test_bundle_file_count_is_capped(self):
        assert self._upload("train.py", b"a").status_code == status.HTTP_201_CREATED
        assert self._upload("predict.py", b"b").status_code == status.HTTP_201_CREATED
        resp = self._upload("eda/notes.md", b"c")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "2 files" in str(resp.json())
        # Overwriting a file that is already in the bundle does not count against the cap.
        assert self._upload("train.py", b"a2").status_code == status.HTTP_201_CREATED

    @parameterized.expand([("upload",), ("delete",)])
    def test_storage_failure_is_a_503(self, action: str):
        self._upload("train.py", b"a")
        storage = self._storage_patcher.new
        with (
            patch.object(storage, "write", side_effect=ObjectStorageError("s3 down")),
            patch.object(storage, "delete", side_effect=ObjectStorageError("s3 down")),
        ):
            if action == "upload":
                resp = self._upload("predict.py", b"b")
            else:
                resp = self.client.post(self._artifacts_url("/delete"), {"path": "train.py"}, format="json")
        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert "s3 down" in str(resp.json())

    @parameterized.expand([("list",), ("upload",)])
    def test_artifact_routes_are_scoped_to_the_parent_pipeline(self, action: str):
        other_pipeline = AutoresearchPipeline.objects.create(
            team=self.team, created_by=self.user, name="Other", target_event="$pageview", horizon_days=7
        )
        url = f"{self.base_url}/{other_pipeline.id}/training_runs/{self.training_run.id}/artifacts"
        if action == "list":
            resp = self.client.get(url)
        else:
            resp = self.client.post(f"{url}/upload", {"path": "train.py", "content_base64": "YQ=="}, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_get_missing_returns_404(self):
        resp = self.client.post(self._artifacts_url("/get"), {"path": "nope.py"}, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_invalid_path_rejected(self):
        resp = self._upload("../escape.py", b"a")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_invalid_base64_rejected(self):
        resp = self.client.post(
            self._artifacts_url("/upload"),
            {"path": "train.py", "content_base64": "not base64!!!"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_training_run_from_other_team_returns_404(self):
        other_org = Organization.objects.create(name="Other")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        other_pipeline = AutoresearchPipeline.objects.create(
            team=other_team, created_by=self.user, name="Other", target_event="$pageview", horizon_days=7
        )
        other_run = AutoresearchTrainingRun.objects.create(pipeline=other_pipeline, status="running")
        # The viewset filters by request team; another team's run is not reachable here.
        resp = self.client.get(f"{self.base_url}/{other_pipeline.id}/training_runs/{other_run.id}/artifacts")
        assert resp.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)


class TestPipelineCreateSerializerValidation(SimpleTestCase):
    # Field- and target-shape validation runs in memory, so these cases never need a DB.
    # The endpoint wiring (bad body -> 400) is covered by the APIBaseTest create tests above.

    def test_required_key_table_covers_every_population_kind(self) -> None:
        # POPULATION_KINDS is derived from the compiler registry in dataset/labeling.py, so a kind
        # registered there reaches this table unannounced. A gap is a 500 on create, not a 400.
        self.assertEqual(set(_POPULATION_KIND_REQUIRED_DAYS), set(POPULATION_KINDS))

    def _serializer(self, **overrides: Any) -> AutoresearchPipelineCreateSerializer:
        data: dict[str, Any] = {"name": "Pipeline", "target_event": "$pageview", **overrides}
        return AutoresearchPipelineCreateSerializer(data=data, context={"get_team": lambda: None})

    @parameterized.expand(
        [
            ("horizon_days_below_min", "horizon_days", 0),
            ("horizon_days_above_max", "horizon_days", 366),
            ("lookback_below_min", "training_lookback_days", 6),
            ("lookback_above_max", "training_lookback_days", 731),
            ("cadence_below_min", "cadence_days", 0),
            ("cadence_above_max", "cadence_days", 366),
            ("iteration_budget_below_min", "iteration_budget", 0),
            ("iteration_budget_above_max", "iteration_budget", 501),
            ("iterations_per_run_below_min", "iterations_per_run", 0),
            ("iterations_per_run_above_max", "iterations_per_run", 51),
            ("research_interval_days_not_a_choice", "research_interval_days", 10),
            ("plateau_iterations_below_min", "plateau_iterations", 0),
            ("success_auc_below_min", "success_auc", -0.1),
            ("success_auc_above_max", "success_auc", 1.5),
        ]
    )
    def test_out_of_range_numeric_field_rejected(self, _name: str, field: str, value: float) -> None:
        serializer = self._serializer(**{field: value})
        assert not serializer.is_valid()
        assert field in serializer.errors

    @parameterized.expand(
        [
            ("not_an_object", ["properties"]),
            ("properties_not_a_list", {"properties": {"key": "email"}}),
            ("unknown_kind", {"kind": "bogus"}),
            ("missing_days", {"kind": "performed_event_within_days"}),
            ("days_not_int", {"kind": "person_first_seen_within_days", "days": "14"}),
            ("days_out_of_range", {"kind": "performed_event_within_days", "days": 100000}),
            ("missing_event_for_repeat", {"kind": "ever_performed_event"}),
            ("too_many_filters", {"properties": [{"key": "k", "type": "person", "operator": "is_set"}] * 21}),
            (
                "too_many_filter_values",
                {"properties": [{"key": "k", "type": "person", "operator": "exact", "value": list(range(201))}]},
            ),
        ]
    )
    def test_uncompilable_population_rejected(self, _name: str, population: Any) -> None:
        serializer = self._serializer(training_population=population)
        assert not serializer.is_valid()
        assert "training_population" in serializer.errors

    @parameterized.expand(
        [
            ("empty", {}),
            ("properties", {"properties": [{"key": "email", "type": "person", "operator": "is_set"}]}),
            ("kind_any_event", {"kind": "performed_event_within_days", "days": 30}),
            ("kind_with_event", {"kind": "ever_performed_event", "event": "checkout"}),
            ("kind_adoption", {"kind": "active_not_performed_target", "active_within_days": 30}),
            ("kind_repeat_target", {"kind": "ever_performed_target"}),
        ]
    )
    def test_compilable_population_accepted(self, _name: str, population: Any) -> None:
        # Field-level only: the full serializer's validate() needs the DB for the
        # output_person_property collision check, which SimpleTestCase forbids.
        assert PopulationDefinitionField().run_validation(population) == population

    @parameterized.expand(
        [
            ("newline", "signup\ncomplete"),
            ("backtick", "signup`whoami`"),
            ("template_braces", "signup {{instructions}}"),
            ("control_char", "signup\x07"),
        ]
    )
    def test_injection_shaped_target_event_rejected(self, _name: str, target_event: str) -> None:
        serializer = self._serializer(target_event=target_event)
        assert not serializer.is_valid()
        assert "target_event" in serializer.errors

    def test_own_prediction_event_rejected_as_target(self) -> None:
        serializer = self._serializer(target_event="autoresearch_prediction")
        assert not serializer.is_valid()
        assert "target_event" in serializer.errors

    @parameterized.expand(
        [
            ("event_with_filters", {"type": "event", "filters": [{"key": "$current_url"}]}),
            ("legacy_event_shape", {"event": "$pageview", "filters": []}),
            ("unknown_type", {"type": "cohort", "cohort_id": 1}),
            ("not_an_object", "action"),
            ("list", [{"type": "event"}]),
            ("action_id_missing", {"type": "action"}),
            ("action_id_string", {"type": "action", "action_id": "1"}),
            ("action_id_bool", {"type": "action", "action_id": True}),
            ("action_id_zero", {"type": "action", "action_id": 0}),
            ("action_id_overflows_int", {"type": "action", "action_id": 1e400}),
        ]
    )
    def test_unsupported_target_definition_rejected(self, _name: str, definition: Any) -> None:
        serializer = self._serializer(target_definition=definition)
        assert not serializer.is_valid()
        assert "target_definition" in serializer.errors

    @parameterized.expand(
        [
            ("space", "predicted p"),
            ("backtick", "predicted`p"),
            ("braces", "predicted{p}"),
            ("newline", "predicted\np"),
            ("posthog_namespace", "$browser"),
        ]
    )
    def test_invalid_output_person_property_shape_rejected(self, _name: str, value: str) -> None:
        serializer = self._serializer(output_person_property=value)
        assert not serializer.is_valid()
        assert "output_person_property" in serializer.errors
