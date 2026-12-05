import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import cast

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, PersonalAPIKey, Project, Team, User
from posthog.models.personal_api_key import hash_key_value
from posthog.models.utils import generate_random_token_personal
from posthog.rate_limit import (
    AIObservabilityBackfillCreateSustainedThrottle,
    AIObservabilityBackfillCreateThrottle,
    AIObservabilityBackfillEstimateSustainedThrottle,
    AIObservabilityBackfillEstimateThrottle,
)

from products.access_control.backend.models.access_control import AccessControl
from products.ai_observability.backend.api.evaluation_backfills import (
    BACKFILL_AI_EVENTS_LAG,
    BACKFILL_RETENTION_MARGIN,
    BACKFILL_START_GRACE,
    connect_with_deadline,
)
from products.ai_observability.backend.backfill_candidates import BackfillScope
from products.ai_observability.backend.models.evaluation_backfill import EvaluationBackfill, EvaluationBackfillStatus
from products.ai_observability.backend.models.evaluations import Evaluation

API_MODULE = "products.ai_observability.backend.api.evaluation_backfills"
CAPTURE = "posthog.event_usage.posthoganalytics.capture"


def _other_team() -> Team:
    org = Organization.objects.create(name="other")
    project = Project.objects.create(id=Team.objects.increment_id_sequence(), organization=org)
    return Team.objects.create(id=project.id, project=project, organization=org)


def _evaluation(
    team: Team,
    conditions: list[dict] | None = None,
    *,
    target: str = "generation",
    target_config: dict | None = None,
) -> Evaluation:
    return Evaluation.objects.create(
        team=team,
        name="e",
        evaluation_type="hog",
        enabled=True,
        evaluation_config={"source": "return true"},
        output_type="boolean",
        output_config={},
        target=target,
        target_config=target_config or {},
        conditions=conditions
        if conditions is not None
        else [{"id": "c1", "properties": [], "rollout_percentage": 100}],
    )


def _body(**overrides) -> dict:
    now = timezone.now()
    return {
        "window_start": (now - timedelta(days=7)).isoformat(),
        "window_end": now.isoformat(),
        **overrides,
    }


def _throttle_request(user: User, personal_api_key: str | None = None) -> Request:
    headers = {"HTTP_AUTHORIZATION": f"Bearer {personal_api_key}"} if personal_api_key else {}
    # ty resolves the DRF Request constructor to its wrapped HttpRequest type; the cast restores it.
    request = cast(Request, Request(APIRequestFactory().post("/", **headers)))
    # Resolve the authenticator first. DRF resets `user` to anonymous when it finds none, which
    # would discard a user assigned before that.
    assert request.successful_authenticator is None
    request.user = user
    return request


def _temporal_client(
    workflow_status: WorkflowExecutionStatus | None = WorkflowExecutionStatus.RUNNING,
    describe_error: Exception | None = None,
) -> MagicMock:
    client = MagicMock()
    client.start_workflow = AsyncMock()
    handle = MagicMock(
        cancel=AsyncMock(),
        describe=AsyncMock(return_value=MagicMock(status=workflow_status), side_effect=describe_error),
    )
    client.get_workflow_handle = MagicMock(return_value=handle)
    return client


def _scope(to_evaluate: int, already_judged: int = 0, *, unit_ids_missing: bool = False) -> BackfillScope:
    return BackfillScope(to_evaluate=to_evaluate, already_judged=already_judged, unit_ids_missing=unit_ids_missing)


def _captured(capture: MagicMock, event: str) -> list[dict]:
    return [call.kwargs["properties"] for call in capture.call_args_list if call.kwargs["event"] == event]


def _workflow_not_found() -> RPCError:
    return RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")


class TestEvaluationBackfillsApi(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.evaluation = _evaluation(self.team, [{"id": "c1", "properties": [], "rollout_percentage": 50}])
        self.url = f"/api/projects/{self.team.id}/evaluations/{self.evaluation.id}/backfills"

    def _running_backfill(
        self,
        evaluation: Evaluation | None = None,
        *,
        age: timedelta | None = None,
        status: EvaluationBackfillStatus = EvaluationBackfillStatus.RUNNING,
    ) -> EvaluationBackfill:
        now = timezone.now()
        evaluation = evaluation or self.evaluation
        backfill = EvaluationBackfill.objects.unscoped().create(
            evaluation=evaluation,
            team=evaluation.team,
            window_start=now - timedelta(days=1),
            window_end=now,
            target="generation",
            conditions=[],
            total_count=1,
            status=status,
            finished_at=None if status == EvaluationBackfillStatus.RUNNING else now,
        )
        if age is not None:
            # created_at is auto_now_add, so ageing the row past BACKFILL_START_GRACE takes an update.
            EvaluationBackfill.objects.unscoped().filter(pk=backfill.pk).update(created_at=now - age)
            backfill.refresh_from_db()
        return backfill

    def _stale_backfill(self, evaluation: Evaluation | None = None) -> EvaluationBackfill:
        return self._running_backfill(evaluation, age=BACKFILL_START_GRACE + timedelta(minutes=1))

    # Guards the wiring and the bucket, not the rate: the team-wide throttle has to reach
    # `get_throttles()`, and a second member of the project has to land in the same bucket, or the
    # count these actions run scales with the number of members and keys again.
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(5))
    @patch("posthog.rate_limit.AIObservabilityBackfillEstimateSustainedThrottle.rate", new="1/hour")
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_estimate_is_rate_limited_across_the_project(self, _enabled, _count):
        cache.clear()
        assert self.client.post(f"{self.url}/estimate/", _body(), format="json").status_code == status.HTTP_200_OK

        second_member = User.objects.create_and_join(self.organization, "backfill-throttle@posthog.com", "testtest")
        self.client.force_login(second_member)

        throttled = self.client.post(f"{self.url}/estimate/", _body(), format="json")
        assert throttled.status_code == status.HTTP_429_TOO_MANY_REQUESTS, throttled.json()

    @parameterized.expand([("enabled", True), ("disabled_draft", False)])
    @patch(CAPTURE)
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(42, already_judged=8))
    def test_estimate_counts_without_creating_a_row(self, _case, enabled, _count, capture):
        self.evaluation.enabled = enabled
        self.evaluation.save()

        response = self.client.post(f"{self.url}/estimate/", _body(), format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["total_units"] == 42
        assert response.json()["already_evaluated_units"] == 8
        assert response.json()["unit_ids_missing"] is False
        assert response.json()["unit"] == "generation"
        assert EvaluationBackfill.objects.unscoped().count() == 0
        [properties] = _captured(capture, "llma evaluation backfill estimated")
        assert properties == {
            **properties,
            "source": "web",
            "evaluation_id": str(self.evaluation.id),
            "target": "generation",
            "evaluation_type": "hog",
            "units_to_evaluate": 42,
            "units_already_evaluated": 8,
            "window_days": 7.0,
            "rerun_existing": False,
        }

    @patch(CAPTURE, side_effect=RuntimeError("capture down"))
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(42))
    def test_a_failed_capture_does_not_fail_the_request(self, _count, _capture):
        response = self.client.post(f"{self.url}/estimate/", _body(), format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()

    @patch(CAPTURE)
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(42))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_create_freezes_conditions_and_starts_workflow(self, connect, _count, capture):
        connect.return_value = _temporal_client()

        response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()
        assert body["total_count"] == 42
        assert body["status"] == EvaluationBackfillStatus.RUNNING
        assert body["conditions"] == [{"properties": [], "rollout_percentage": 50}]
        assert body["rerun_existing"] is False

        row = EvaluationBackfill.objects.unscoped().get(pk=body["id"])
        assert row.team_id == self.team.id
        assert row.target == "generation"

        call = connect.return_value.start_workflow.call_args
        assert call.args[0] == "llma-evaluation-backfill"
        assert call.args[1].backfill_id == str(row.id)
        assert call.args[1].team_id == self.team.id
        assert call.kwargs["id"] == f"llma-evaluation-backfill-{row.id}"
        assert call.kwargs["task_queue"] == settings.LLMA_TASK_QUEUE

        [properties] = _captured(capture, "llma evaluation backfill started")
        assert properties == {
            **properties,
            "source": "web",
            "backfill_id": str(row.id),
            "total_count": 42,
            "units_to_evaluate": 42,
            "evaluation_type": "hog",
            "rerun_existing": False,
        }

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(7))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_create_uses_submitted_conditions_and_rerun_flag(self, connect, _count):
        connect.return_value = _temporal_client()
        conditions = [
            {"id": "sent", "properties": [{"key": "x", "value": "y", "type": "event"}], "rollout_percentage": 10}
        ]

        response = self.client.post(f"{self.url}/", _body(conditions=conditions, rerun_existing=True), format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()
        assert body["rerun_existing"] is True
        assert body["conditions"] == [
            {"properties": [{"key": "x", "value": "y", "type": "event"}], "rollout_percentage": 10}
        ]

    @parameterized.expand(
        [
            ("workflow_running", WorkflowExecutionStatus.RUNNING, None),
            # A concurrent create that has not reached start_workflow yet leaves nothing to
            # describe, and its row must survive the probe rather than be treated as stale.
            ("workflow_not_started_yet", None, None),
            ("workflow_unknown_to_temporal", None, _workflow_not_found()),
        ]
    )
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(7))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_create_rejects_a_second_backfill_while_a_recent_row_is_active(
        self, _case, workflow_status, describe_error, connect, _count
    ):
        connect.return_value = _temporal_client(workflow_status, describe_error)
        active = self._running_backfill()

        response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already has a running backfill" in response.json()["detail"]
        active.refresh_from_db()
        assert active.status == EvaluationBackfillStatus.RUNNING

    @parameterized.expand(
        [
            ("workflow_completed", WorkflowExecutionStatus.COMPLETED, None),
            ("workflow_failed", WorkflowExecutionStatus.FAILED, None),
            ("workflow_gone", None, None),
            ("workflow_unknown_to_temporal", None, _workflow_not_found()),
        ]
    )
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(7))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_create_releases_an_old_row_whose_workflow_is_no_longer_running(
        self, _case, workflow_status, describe_error, connect, _count
    ):
        connect.return_value = _temporal_client(workflow_status, describe_error)
        stale = self._stale_backfill()

        with patch("posthog.temporal.ai_observability.evaluation_backfill.ph_background_capture") as capture:
            response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        stale.refresh_from_db()
        assert stale.status == EvaluationBackfillStatus.INTERRUPTED
        assert stale.status_reason == "workflow_not_running"
        assert stale.finished_at is not None
        finished = [
            call.kwargs["properties"]
            for call in capture.return_value.call_args_list
            if call.kwargs["event"] == "llma evaluation backfill finished"
        ]
        assert [(event["backfill_id"], event["status"], event["stop_reason"]) for event in finished] == [
            (str(stale.pk), "failed", "workflow_not_running")
        ]

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(7))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_create_refuses_when_an_old_rows_workflow_still_runs(self, connect, _count):
        connect.return_value = _temporal_client(WorkflowExecutionStatus.RUNNING)
        active = self._stale_backfill()

        response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "already has a running backfill" in response.json()["detail"]
        active.refresh_from_db()
        assert active.status == EvaluationBackfillStatus.RUNNING

    @parameterized.expand(
        [
            ("temporal_answers_running", None, None),
            # The answers Temporal cannot give are the expensive ones, and the list still returns
            # 200 for them, so the tab keeps polling at its floor and only the cache holds the rate.
            ("temporal_cannot_be_reached", RuntimeError("temporal down"), None),
            ("describe_fails", None, RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")),
        ]
    )
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_an_alive_answer_is_reused_instead_of_probing_temporal_again(
        self, _case, connect_error, describe_error, connect
    ):
        if connect_error is not None:
            connect.side_effect = connect_error
        else:
            connect.return_value = _temporal_client(describe_error=describe_error)
        stale = self._stale_backfill()

        for _ in range(3):
            assert self.client.get(f"{self.url}/").status_code == status.HTTP_200_OK

        assert connect.call_count == 1
        stale.refresh_from_db()
        assert stale.status == EvaluationBackfillStatus.RUNNING

    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_list_releases_an_old_row_whose_workflow_is_gone(self, connect):
        connect.return_value = _temporal_client(None)
        stale = self._stale_backfill()

        response = self.client.get(f"{self.url}/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["results"][0]["status"] == EvaluationBackfillStatus.INTERRUPTED
        stale.refresh_from_db()
        assert stale.status == EvaluationBackfillStatus.INTERRUPTED

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(7))
    @patch(f"{API_MODULE}.connect_with_deadline", side_effect=RuntimeError("temporal down"))
    def test_create_keeps_refusing_when_temporal_cannot_be_reached(self, _connect, _count):
        stale = self._stale_backfill()

        response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already has a running backfill" in response.json()["detail"]
        stale.refresh_from_db()
        assert stale.status == EvaluationBackfillStatus.RUNNING

    @parameterized.expand(["start_after_end", "entirely_in_future", "expired_retention_day"])
    @time_machine.travel("2024-03-01T12:00:00Z", tick=False)
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(3))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_create_rejects_bad_windows(self, case: str, connect: MagicMock, _count: MagicMock) -> None:
        connect.return_value = _temporal_client()
        now = timezone.now()
        windows = {
            "start_after_end": (now, now - timedelta(days=1)),
            "entirely_in_future": (now + timedelta(days=1), now + timedelta(days=2)),
            "expired_retention_day": (
                datetime.fromisoformat("2024-01-31T18:00:00+00:00"),
                datetime.fromisoformat("2024-02-01T00:00:00+00:00"),
            ),
        }
        window_start, window_end = windows[case]

        for path in (f"{self.url}/estimate/", f"{self.url}/"):
            response = self.client.post(
                path,
                {"window_start": window_start.isoformat(), "window_end": window_end.isoformat()},
                format="json",
            )

            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert EvaluationBackfill.objects.unscoped().count() == 0

    @time_machine.travel("2024-03-01T12:00:00Z", tick=False)
    def test_a_team_with_extended_retention_backfills_its_whole_retention(self) -> None:
        with override_settings(AI_EVENTS_RETENTION_DAYS_BY_TEAM={self.team.pk: 90}):
            reachable = self.client.post(
                f"{self.url}/estimate/",
                _body(window_start="2023-11-01T00:00:00+00:00", window_end="2024-02-01T00:00:00+00:00"),
                format="json",
            )
            expired = self.client.post(
                f"{self.url}/estimate/",
                _body(window_start="2023-11-01T00:00:00+00:00", window_end="2023-12-01T00:00:00+00:00"),
                format="json",
            )

        assert reachable.status_code == status.HTTP_200_OK, reachable.json()
        assert datetime.fromisoformat(reachable.json()["window_start"]) == datetime.fromisoformat(
            "2023-12-03T00:00:00+00:00"
        )
        assert expired.status_code == status.HTTP_400_BAD_REQUEST
        assert "within the last 90 days" in expired.json()["detail"]

    @parameterized.expand(["evaluation_has_no_conditions", "explicit_empty_list"])
    def test_rejects_a_backfill_with_no_condition_sets(self, case):
        body = _body()
        if case == "evaluation_has_no_conditions":
            self.evaluation.conditions = []
            self.evaluation.save()
        else:
            body["conditions"] = []

        for path in (f"{self.url}/", f"{self.url}/estimate/"):
            response = self.client.post(path, body, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST, (path, response.json())
            assert "at least one condition set" in response.json()["detail"]
        assert EvaluationBackfill.objects.unscoped().count() == 0

    @parameterized.expand(
        [
            ("2024-02-29T23:59:59Z", "2023-12-01T00:00:00+00:00", "2024-01-31T00:00:00+00:00"),
            ("2024-03-01T00:00:00Z", "2023-12-01T00:00:00+00:00", "2024-02-01T00:00:00+00:00"),
            ("2024-03-01T12:00:00Z", "2023-12-01T00:00:00+00:00", "2024-02-01T00:00:00+00:00"),
            ("2024-03-01T12:00:00Z", "2024-02-15T07:30:00+05:30", "2024-02-15T02:00:00+00:00"),
        ]
    )
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(3))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_clamps_a_window_to_ai_events_retention(
        self, now_iso: str, requested_start: str, retained_start: str, connect: MagicMock, _count: MagicMock
    ) -> None:
        connect.return_value = _temporal_client()
        with time_machine.travel(now_iso, tick=False):
            now = timezone.now()
            body = _body(window_start=requested_start, window_end=(now + timedelta(days=1)).isoformat())

            estimate = self.client.post(f"{self.url}/estimate/", body, format="json")
            assert estimate.status_code == status.HTTP_200_OK, estimate.json()
            expected_end = now - BACKFILL_AI_EVENTS_LAG
            expected_start = datetime.fromisoformat(retained_start)
            assert datetime.fromisoformat(estimate.json()["window_end"]) == expected_end
            assert datetime.fromisoformat(estimate.json()["window_start"]) == expected_start

            created = self.client.post(f"{self.url}/", body, format="json")
            assert created.status_code == status.HTTP_201_CREATED, created.json()
            row = EvaluationBackfill.objects.unscoped().get(pk=created.json()["id"])
            assert row.window_end == expected_end
            assert row.window_start == expected_start

    @parameterized.expand(
        [
            ("a trace settles over its fixed window", "trace", {"strategy": "fixed_window", "window_seconds": 1800}),
            (
                "a session settles no later than its max age",
                "session",
                {"strategy": "inactivity", "quiet_period_seconds": 3600, "max_age_seconds": 7200},
            ),
        ]
    )
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(3))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_holds_the_window_back_from_units_the_live_path_is_still_grading(
        self, _case, target, target_config, connect, _count
    ):
        connect.return_value = _temporal_client()
        evaluation = _evaluation(self.team, target=target, target_config=target_config)
        url = f"/api/projects/{self.team.id}/evaluations/{evaluation.id}/backfills"
        now = timezone.now()
        hold = timedelta(seconds=target_config.get("max_age_seconds") or target_config["window_seconds"])

        estimate = self.client.post(f"{url}/estimate/", _body(), format="json")
        assert estimate.status_code == status.HTTP_200_OK, estimate.json()
        window_end = datetime.fromisoformat(estimate.json()["window_end"])
        assert abs(window_end - (now - hold)) < timedelta(seconds=30)

        # A range that ends inside the hold has nothing the live path has finished with.
        too_recent = _body(window_start=(now - hold / 2).isoformat())
        refused = self.client.post(f"{url}/", too_recent, format="json")
        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert "has to end before that" in refused.json()["detail"]
        assert EvaluationBackfill.objects.unscoped().count() == 0

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(3))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_a_generation_backfill_stops_short_of_the_ai_events_lag(self, connect, _count):
        connect.return_value = _temporal_client()
        margin = BACKFILL_AI_EVENTS_LAG
        before = timezone.now()

        estimate = self.client.post(f"{self.url}/estimate/", _body(), format="json")

        after = timezone.now()
        assert estimate.status_code == status.HTTP_200_OK, estimate.json()
        assert before - margin <= datetime.fromisoformat(estimate.json()["window_end"]) <= after - margin

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(3))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_clamps_the_window_to_the_projects_drop_threshold(self, connect, _count):
        connect.return_value = _temporal_client()
        self.team.drop_events_older_than = timedelta(days=3)
        self.team.save()
        now = timezone.now()
        body = _body(window_start=(now - timedelta(days=20)).isoformat())

        created = self.client.post(f"{self.url}/", body, format="json")

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        row = EvaluationBackfill.objects.unscoped().get(pk=created.json()["id"])
        # The margin buys the walk time to reach the oldest units before their verdicts age out.
        expected = now - timedelta(days=3) + BACKFILL_RETENTION_MARGIN
        assert abs(row.window_start - expected) < timedelta(seconds=5)

    @parameterized.expand(
        [
            # Past the margin the message has to quote the reach, which is the threshold minus it.
            (
                "days",
                timedelta(days=3),
                "Backfills on this project can only reach back 2 days, because older events are dropped. "
                "Try a more recent range.",
            ),
            (
                "fractional_days",
                timedelta(days=1, hours=12),
                "Backfills on this project can only reach back 12 hours, because older events are dropped. "
                "Try a more recent range.",
            ),
            # The margin alone leaves no window at all, so the project cannot backfill anything.
            (
                "threshold_at_the_margin",
                timedelta(days=1),
                "Backfills are not available for this project because it drops events older than 1 day.",
            ),
            # A reach under an hour would render as "about 0 hours", so it is refused instead.
            (
                "reach_under_an_hour",
                timedelta(days=1, minutes=30),
                "Backfills are not available for this project because it drops events older than about 1 day.",
            ),
            (
                "threshold_under_the_margin",
                timedelta(hours=6),
                "Backfills are not available for this project because it drops events older than 6 hours.",
            ),
        ]
    )
    def test_rejects_a_window_entirely_older_than_the_drop_threshold(self, _case, threshold, expected_detail):
        self.team.drop_events_older_than = threshold
        self.team.save()
        now = timezone.now()
        body = _body(
            window_start=(now - timedelta(days=10)).isoformat(),
            window_end=(now - timedelta(days=9)).isoformat(),
        )

        response = self.client.post(f"{self.url}/", body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == expected_detail
        assert EvaluationBackfill.objects.unscoped().count() == 0

    @parameterized.expand(
        [
            ("hogql_that_does_not_parse", {"type": "hogql", "key": "not ! valid"}),
            # Outside strict mode these two compile to a constant true instead of a filter, which
            # would run the backfill over every unit in the window rather than the ones asked for.
            ("filter_row_left_without_a_value", {"type": "event", "key": "$ai_model", "operator": "exact"}),
            ("filter_of_a_type_that_does_not_exist", {"type": "nonsense", "key": "x", "value": "y"}),
        ]
    )
    def test_a_condition_the_query_cannot_apply_is_a_bad_request(self, _case, property_filter):
        body = _body(conditions=[{"id": "c1", "properties": [property_filter], "rollout_percentage": 100}])

        for path in (f"{self.url}/", f"{self.url}/estimate/"):
            response = self.client.post(path, body, format="json")

            assert response.status_code == status.HTTP_400_BAD_REQUEST, (path, response.json())
            assert response.json()["detail"] == "A condition could not be applied. Check the filters and try again."
        assert EvaluationBackfill.objects.unscoped().count() == 0

    @patch(CAPTURE)
    def test_a_disabled_evaluation_cannot_be_backfilled(self, capture):
        self.evaluation.enabled = False
        self.evaluation.save()

        response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == "Enable the evaluation before backfilling it."
        assert EvaluationBackfill.objects.unscoped().count() == 0
        capture.assert_not_called()

    @parameterized.expand(["list", "estimate"])
    def test_another_teams_evaluation_is_not_addressable(self, case):
        other_evaluation = _evaluation(_other_team())
        url = f"/api/projects/{self.team.id}/evaluations/{other_evaluation.id}/backfills"

        if case == "list":
            response = self.client.get(f"{url}/")
        else:
            response = self.client.post(f"{url}/estimate/", _body(), format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()

    @parameterized.expand(
        [
            ("nothing_matched", 0, "No generations in this range"),
            # An enabled evaluation covers its own traffic, so a full range is the common zero.
            ("everything_judged", 9, "Every generation in this range already has a result"),
        ]
    )
    def test_create_rejects_a_window_with_nothing_to_evaluate(self, _case, already_judged, expected_detail):
        with patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(0, already_judged)):
            response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_detail in response.json()["detail"]
        assert EvaluationBackfill.objects.unscoped().count() == 0

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(0, unit_ids_missing=True))
    def test_estimate_and_create_report_a_session_window_without_session_ids(self, _count: MagicMock) -> None:
        evaluation = _evaluation(
            self.team,
            target="session",
            target_config={"strategy": "inactivity", "quiet_period_seconds": 3600, "max_age_seconds": 7200},
        )
        url = f"/api/projects/{self.team.id}/evaluations/{evaluation.id}/backfills"

        estimate = self.client.post(f"{url}/estimate/", _body(), format="json")
        created = self.client.post(f"{url}/", _body(), format="json")

        assert estimate.status_code == status.HTTP_200_OK, estimate.json()
        assert estimate.json()["unit_ids_missing"] is True
        assert created.status_code == status.HTTP_400_BAD_REQUEST
        assert "$ai_session_id" in created.json()["detail"]
        assert EvaluationBackfill.objects.unscoped().count() == 0
        # The counter reads the flag only when asked, so each endpoint has to ask.
        assert [call.kwargs["report_unit_ids_missing"] for call in _count.call_args_list] == [True, True]

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(5))
    @patch(f"{API_MODULE}.connect_with_deadline", side_effect=RuntimeError("temporal down"))
    def test_create_rolls_back_row_when_temporal_is_unreachable(self, _connect, _count):
        response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code >= 500
        assert EvaluationBackfill.objects.unscoped().count() == 0

    @patch(CAPTURE)
    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(5))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_create_keeps_the_row_when_the_start_result_is_unknown(self, connect, _count, capture):
        connect.return_value = _temporal_client()
        connect.return_value.start_workflow.side_effect = RuntimeError("stream closed")

        response = self.client.post(f"{self.url}/", _body(), format="json")

        assert response.status_code >= 500
        row = EvaluationBackfill.objects.unscoped().get()
        assert row.status == EvaluationBackfillStatus.RUNNING
        assert _captured(capture, "llma evaluation backfill started") == []

    @patch(CAPTURE)
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_cancel_marks_terminal_and_is_idempotent(self, connect, capture):
        connect.return_value = _temporal_client()
        backfill = self._running_backfill()

        first = self.client.post(f"{self.url}/{backfill.id}/cancel/", format="json")
        assert first.status_code == status.HTTP_200_OK, first.json()
        assert first.json()["status"] == EvaluationBackfillStatus.CANCELLED
        assert first.json()["finished_at"] is not None
        connect.return_value.get_workflow_handle.assert_called_once_with(f"llma-evaluation-backfill-{backfill.id}")
        connect.return_value.get_workflow_handle.return_value.cancel.assert_awaited_once()

        second = self.client.post(f"{self.url}/{backfill.id}/cancel/", format="json")
        assert second.status_code == status.HTTP_200_OK
        assert second.json()["status"] == EvaluationBackfillStatus.CANCELLED
        assert second.json()["finished_at"] == first.json()["finished_at"]
        [properties] = _captured(capture, "llma evaluation backfill cancelled")
        assert properties == {**properties, "source": "web", "backfill_id": str(backfill.id), "total_count": 1}

    def test_list_breaks_created_at_ties_by_ascending_id(self):
        ids = sorted(str(self._running_backfill(status=EvaluationBackfillStatus.COMPLETED).id) for _ in range(5))
        # created_at is auto_now_add, so tying the rows to one timestamp takes an update.
        EvaluationBackfill.objects.unscoped().filter(pk__in=ids).update(created_at=timezone.now())

        walked: list[str] = []
        for offset in range(0, len(ids), 2):
            response = self.client.get(f"{self.url}/?limit=2&offset={offset}")
            assert response.status_code == status.HTTP_200_OK, response.json()
            walked.extend(row["id"] for row in response.json()["results"])

        assert walked == ids

    def test_list_is_scoped_to_evaluation_and_team(self):
        mine = self._running_backfill()
        self._running_backfill(_evaluation(_other_team()))

        response = self.client.get(f"{self.url}/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["id"] for row in response.json()["results"]] == [str(mine.id)]


class TestEvaluationBackfillsAccessControl(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.evaluation = _evaluation(self.team)
        self.url = f"/api/projects/{self.team.id}/evaluations/{self.evaluation.id}/backfills"
        self.viewer = User.objects.create_and_join(self.organization, "backfill-viewer@posthog.com", "testtest")
        self.viewer_membership = OrganizationMembership.objects.get(user=self.viewer, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="evaluation",
            resource_id=None,
            access_level="viewer",
            organization_member=self.viewer_membership,
        )
        self.client.force_login(self.viewer)

    def _grant_editor_on_this_evaluation(self) -> None:
        AccessControl.objects.create(
            team=self.team,
            resource="evaluation",
            resource_id=str(self.evaluation.id),
            access_level="editor",
            organization_member=self.viewer_membership,
        )

    def _authenticate_viewer_with_api_key(self, scopes: list[str]) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="backfill key", user=self.viewer, secure_value=hash_key_value(key_value), scopes=scopes
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key_value}")

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(4))
    def test_viewer_can_estimate_but_cannot_create(self, _count):
        body = _body()

        estimate = self.client.post(f"{self.url}/estimate/", body, format="json")
        assert estimate.status_code == status.HTTP_200_OK, estimate.json()
        assert estimate.json()["total_units"] == 4

        created = self.client.post(f"{self.url}/", body, format="json")
        assert created.status_code == status.HTTP_403_FORBIDDEN, created.json()
        assert EvaluationBackfill.objects.unscoped().count() == 0

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(4))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_editor_on_this_evaluation_can_create_despite_being_a_viewer_on_the_resource(self, connect, _count):
        connect.return_value = _temporal_client()
        self._grant_editor_on_this_evaluation()

        created = self.client.post(f"{self.url}/", _body(), format="json")

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        assert EvaluationBackfill.objects.unscoped().count() == 1

    @patch(f"{API_MODULE}.count_backfill_candidates", return_value=_scope(4))
    @patch(f"{API_MODULE}.connect_with_deadline")
    def test_a_personal_api_key_reaches_the_same_per_evaluation_grant_as_a_session(self, connect, _count):
        connect.return_value = _temporal_client()
        self._grant_editor_on_this_evaluation()
        self._authenticate_viewer_with_api_key(["evaluation:write"])

        created = self.client.post(f"{self.url}/", _body(), format="json")

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        assert EvaluationBackfill.objects.unscoped().count() == 1

    @parameterized.expand(
        [
            ("without_the_grant", False, ["evaluation:write"]),
            ("read_scope_only", True, ["evaluation:read"]),
        ]
    )
    def test_a_personal_api_key_is_still_refused_without_write_access(self, _case, grant_editor, scopes):
        if grant_editor:
            self._grant_editor_on_this_evaluation()
        self._authenticate_viewer_with_api_key(scopes)

        created = self.client.post(f"{self.url}/", _body(), format="json")

        assert created.status_code == status.HTTP_403_FORBIDDEN, created.json()
        assert EvaluationBackfill.objects.unscoped().count() == 0


class TestBackfillThrottleBuckets(APIBaseTest):
    @parameterized.expand(
        [
            ("estimate", AIObservabilityBackfillEstimateThrottle),
            ("create", AIObservabilityBackfillCreateThrottle),
        ]
    )
    def test_two_users_on_one_project_do_not_share_a_bucket(self, _case, throttle_class):
        other_user = User.objects.create_and_join(self.organization, "backfill-second@posthog.com", "testtest")
        view = SimpleNamespace(team_id=self.team.id)
        throttle = throttle_class()

        keys = [throttle.get_cache_key(_throttle_request(user), view) for user in (self.user, other_user, self.user)]

        assert keys[0] != keys[1]
        assert keys[0] == keys[2]

    @parameterized.expand(
        [
            ("estimate", AIObservabilityBackfillEstimateThrottle),
            ("create", AIObservabilityBackfillCreateThrottle),
        ]
    )
    def test_each_personal_api_key_gets_its_own_bucket(self, _case, throttle_class):
        view = SimpleNamespace(team_id=self.team.id)
        throttle = throttle_class()
        first_key, second_key = (self._personal_api_key(f"key-{index}") for index in (1, 2))

        session = throttle.get_cache_key(_throttle_request(self.user), view)
        first = throttle.get_cache_key(_throttle_request(self.user, personal_api_key=first_key), view)
        second = throttle.get_cache_key(_throttle_request(self.user, personal_api_key=second_key), view)

        assert len({session, first, second}) == 3

    @parameterized.expand(
        [
            ("estimate", AIObservabilityBackfillEstimateSustainedThrottle),
            ("create", AIObservabilityBackfillCreateSustainedThrottle),
        ]
    )
    def test_the_sustained_bucket_is_one_per_project(self, _case, throttle_class):
        other_user = User.objects.create_and_join(self.organization, "backfill-third@posthog.com", "testtest")
        view = SimpleNamespace(team_id=self.team.id)
        throttle = throttle_class()
        key = self._personal_api_key("key-sustained")

        keys = {
            throttle.get_cache_key(_throttle_request(self.user), view),
            throttle.get_cache_key(_throttle_request(other_user), view),
            throttle.get_cache_key(_throttle_request(self.user, personal_api_key=key), view),
        }

        assert len(keys) == 1

    def _personal_api_key(self, label: str) -> str:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label=label, user=self.user, secure_value=hash_key_value(key_value), scopes=["evaluation:write"]
        )
        return key_value


def test_a_stalled_temporal_connect_gives_up_at_the_deadline() -> None:
    async def stall() -> None:
        await asyncio.Event().wait()

    with (
        patch(f"{API_MODULE}.async_connect", new=stall),
        patch(f"{API_MODULE}.TEMPORAL_REQUEST_TIMEOUT", timedelta(milliseconds=10)),
        pytest.raises(TimeoutError),
    ):
        connect_with_deadline()
