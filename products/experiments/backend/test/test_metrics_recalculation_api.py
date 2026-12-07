import contextlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import APIBaseTest
from unittest import mock

from django.conf import settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.hogql.errors import ExposedHogQLError

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership
from posthog.token_bucket import BucketUnavailable, Budget

from products.access_control.backend.models.access_control import AccessControl
from products.experiments.backend.metric_calculation.config import (
    CALCULATION_KEY_V2_FLAG,
    get_metric_calculation_config,
)
from products.experiments.backend.metric_calculation.results import _recalc_fingerprint
from products.experiments.backend.models.experiment import (
    Experiment,
    ExperimentMetricResult,
    ExperimentMetricsRecalculation,
)
from products.experiments.backend.presentation.views import EnterpriseExperimentsViewSet
from products.experiments.backend.recalculation.admission import (
    RECALCULATION_AGE_LIMIT_FEATURE_FLAG,
    RECALCULATION_WINDOW_TOO_LONG_MESSAGE,
)
from products.experiments.backend.recalculation.payloads import RUN_ENTRY_HIDDEN_MESSAGE
from products.experiments.backend.temporal.models import ExperimentMetricsRecalculationWorkflowInputs
from products.experiments.backend.temporal.recalculation.calculation import (
    _calculate_experiment_metric_for_recalculation_sync,
)
from products.experiments.backend.temporal.recalculation.routing import RECALCULATION_ACTIVITY_QUEUE_FEATURE_FLAG
from products.experiments.backend.test.utils import patch_calculation_key_version, pause_recalculations
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.warehouse_sources.backend.facade.models import ExternalDataSource


def _mean_metric(uuid: str) -> dict:
    return {
        "uuid": uuid,
        "kind": "ExperimentMetric",
        "metric_type": "mean",
        "source": {"kind": "EventsNode", "event": "purchase"},
    }


def _session_headers(test: APIBaseTest) -> dict[str, str]:
    return {}


def _personal_api_key_headers(test: APIBaseTest) -> dict[str, str]:
    token = test.create_personal_api_key_with_scopes(["experiment:write"])
    test.client.logout()
    return {"Authorization": f"Bearer {token}"}


def _personal_api_key_mcp_headers(test: APIBaseTest) -> dict[str, str]:
    return {**_personal_api_key_headers(test), "User-Agent": "posthog/mcp-server; version: 1.0.0"}


_BUDGET = "products.experiments.backend.recalculation.rate_limit.ORGANIZATION_RECALCULATION_BUDGET"

_JOB_FIELDS = frozenset(
    {
        "id",
        "experiment_id",
        "status",
        "total_metrics",
        "completed_metrics",
        "failed_metrics",
        "metric_errors",
        "created_at",
        "started_at",
        "completed_at",
        "query_to",
    }
)
_RUN_FIELDS = _JOB_FIELDS | {"metric_retries", "results", "rows_read", "estimated_rows_total"}
_LATEST_FIELDS = _RUN_FIELDS | {"active_run", "result_source", "exceeds_recalculation_age_limit"}
_NOT_STARTED = frozenset({"started_at", "completed_at", "query_to"})
_NO_LIVE_PROGRESS = frozenset({"rows_read", "estimated_rows_total"})


def _fields_and_nulls(body: dict) -> tuple[frozenset[str], frozenset[str]]:
    return frozenset(body), frozenset(field for field, value in body.items() if value is None)


def _calculation_key(experiment: Experiment, metric_uuid: str, *, other_version: bool = False) -> str:
    calculation_config = get_metric_calculation_config(experiment, metric_uuid)
    assert calculation_config is not None
    if other_version:
        return calculation_config.key_for_version(3 - calculation_config.settings.key_version)
    return calculation_config.calculation_key()


class TestMetricsRecalculationAPI(APIBaseTest):
    def _flag(self, key: str) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key=key,
            name=f"Flag for {key}",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "name": "Control", "rollout_percentage": 50},
                        {"key": "test", "name": "Test", "rollout_percentage": 50},
                    ]
                },
            },
        )

    def _launched_experiment(self, flag_key: str = "api-flag") -> Experiment:
        exp = Experiment.objects.create(
            team=self.team,
            created_by=self.user,
            feature_flag=self._flag(flag_key),
            name="exp",
            start_date=timezone.now() - timedelta(days=30),
        )
        exp.metrics = [_mean_metric("m1")]
        exp.save()
        return exp

    def _post_manual(self, exp: Experiment, headers: dict[str, str]):
        return self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json", headers=headers)

    def _post_url(self, exp_id: int) -> str:
        return f"/api/projects/{self.team.id}/experiments/{exp_id}/metrics_recalculation/"

    def _latest_url(self, exp_id: int) -> str:
        return f"/api/projects/{self.team.id}/experiments/{exp_id}/metrics_recalculation/latest/"

    def _by_id_url(self, exp_id: int, recalc_id: str) -> str:
        return f"/api/projects/{self.team.id}/experiments/{exp_id}/metrics_recalculation/{recalc_id}/"

    # ------------------------------------------------------------------
    # POST /metrics_recalculation/
    # ------------------------------------------------------------------

    @parameterized.expand(
        [
            # name, activity queue flag outcome, expected activity_task_queue, calculation key version of the team
            ("activity_queue_flag_off", False, None, 1),
            ("activity_queue_flag_on", True, settings.EXPERIMENTS_RECALCULATION_ACTIVITY_TASK_QUEUE, 1),
            ("activity_queue_flag_error", RuntimeError("flags down"), None, 1),
            ("key_version_2", False, None, 2),
        ]
    )
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_creates_and_starts_workflow(
        self,
        _name: str,
        flag_outcome: bool | Exception,
        expected_activity_task_queue: str | None,
        key_version: int,
        mock_run,
        mock_connect,
    ):
        def evaluate_flag(key: str, *args, **kwargs) -> bool:
            if key != RECALCULATION_ACTIVITY_QUEUE_FEATURE_FLAG:
                return False
            if isinstance(flag_outcome, Exception):
                raise flag_outcome
            return flag_outcome

        exp = self._launched_experiment()
        with (
            mock.patch(
                "products.experiments.backend.organization_flags.feature_enabled_or_false", side_effect=evaluate_flag
            ),
            mock.patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *args, **kwargs: key == CALCULATION_KEY_V2_FLAG and key_version == 2,
            ),
        ):
            resp = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        body = resp.json()
        assert body["status"] == "pending"
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 1
        assert mock_run.called
        mock_connect.return_value.start_workflow.assert_called_once_with(
            "experiment-metrics-recalculation-workflow",
            ExperimentMetricsRecalculationWorkflowInputs(
                recalculation_id=body["id"],
                activity_task_queue=expected_activity_task_queue,
                calculation_key_version=key_version,
            ),
            id=f"experiment-metrics-recalculation-{body['id']}",
            task_queue=settings.EXPERIMENTS_RECALCULATION_TASK_QUEUE,
        )

    @parameterized.expand(
        [
            (
                "personal_api_key_mcp_user_agent",
                _personal_api_key_headers,
                {"User-Agent": "posthog/mcp-server; version: 1.0.0"},
                ExperimentMetricsRecalculation.Trigger.AGENT_MCP,
            ),
            (
                "personal_api_key_mcp_header_only",
                _personal_api_key_headers,
                {"X-PostHog-Client": "mcp"},
                ExperimentMetricsRecalculation.Trigger.API,
            ),
            (
                "session_mcp_user_agent",
                _session_headers,
                {"User-Agent": "posthog/mcp-server; version: 1.0.0", "X-PostHog-Client": "mcp"},
                ExperimentMetricsRecalculation.Trigger.MANUAL,
            ),
        ]
    )
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_attributes_mcp_only_to_token_requests_with_the_mcp_user_agent(
        self,
        _name: str,
        auth_headers: Callable[[APIBaseTest], dict[str, str]],
        client_headers: dict[str, str],
        expected_trigger: str,
        mock_run,
        mock_connect,
    ):
        exp = self._launched_experiment()
        headers = {**auth_headers(self), **client_headers}
        resp = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json", headers=headers)
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert ExperimentMetricsRecalculation.objects.get(experiment=exp).trigger == expected_trigger

    @parameterized.expand(
        [
            ("session_manual", _session_headers, "manual", ExperimentMetricsRecalculation.Trigger.MANUAL),
            (
                "session_stale_refresh",
                _session_headers,
                "stale_refresh",
                ExperimentMetricsRecalculation.Trigger.STALE_REFRESH,
            ),
            (
                "personal_api_key_manual",
                _personal_api_key_headers,
                "manual",
                ExperimentMetricsRecalculation.Trigger.API,
            ),
            (
                "personal_api_key_stale_refresh",
                _personal_api_key_headers,
                "stale_refresh",
                ExperimentMetricsRecalculation.Trigger.API,
            ),
            (
                "personal_api_key_manual_retry",
                _personal_api_key_headers,
                "manual_retry",
                ExperimentMetricsRecalculation.Trigger.API_RETRY,
            ),
            (
                "personal_api_key_metric_config_change",
                _personal_api_key_headers,
                "metric_config_change",
                ExperimentMetricsRecalculation.Trigger.API_RETRY,
            ),
            (
                "personal_api_key_heal_latest_run",
                _personal_api_key_headers,
                "heal_latest_run",
                ExperimentMetricsRecalculation.Trigger.API_RETRY,
            ),
        ]
    )
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_without_mcp_client_sets_trigger_by_credential(
        self,
        _name: str,
        auth_headers: Callable[[APIBaseTest], dict[str, str]],
        trigger: str,
        expected_trigger: str,
        mock_run,
        mock_connect,
    ):
        exp = self._launched_experiment()
        headers = auth_headers(self)
        resp = self.client.post(self._post_url(exp.id), {"trigger": trigger}, format="json", headers=headers)
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert ExperimentMetricsRecalculation.objects.get(experiment=exp).trigger == expected_trigger

    @parameterized.expand(
        [
            ("refresh_button", True, {"trigger": "manual"}, {}, True),
            ("retry_button", True, {"trigger": "manual_retry"}, {}, True),
            ("page_load", True, {"trigger": "cold_run"}, {}, False),
            ("mcp_agent", True, {"trigger": "manual"}, {"X-PostHog-Client": "mcp"}, False),
            ("script_without_a_trigger", False, {}, {}, False),
            ("script_sending_retry", False, {"trigger": "manual_retry"}, {}, False),
        ]
    )
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_clears_query_failures_only_for_a_button_in_a_browser_session(
        self,
        _name: str,
        browser_session: bool,
        body: dict[str, str],
        headers: dict[str, str],
        clears_query_failures: bool,
        mock_run,
        mock_connect,
    ) -> None:
        exp = self._launched_experiment()
        if not browser_session:
            api_key = self.create_personal_api_key_with_scopes(["experiment:write"])
            self.client.logout()
            headers = {**headers, "authorization": f"Bearer {api_key}"}
        resp = self.client.post(self._post_url(exp.id), body, format="json", headers=headers)
        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert ExperimentMetricsRecalculation.objects.get(experiment=exp).clears_query_failures is clears_query_failures

    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_returns_only_the_job_fields(self, mock_run, mock_connect):
        exp = self._launched_experiment()
        created = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")
        reused = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")

        assert [(response.status_code, _fields_and_nulls(response.json())) for response in (created, reused)] == [
            (status.HTTP_201_CREATED, (_JOB_FIELDS | {"is_existing"}, _NOT_STARTED)),
            (status.HTTP_200_OK, (_JOB_FIELDS | {"is_existing"}, _NOT_STARTED)),
        ]

    def _run_in_state(self, exp: Experiment, run_status: str) -> ExperimentMetricsRecalculation:
        if run_status == "failed":
            entry = {
                "error_type": "timeout",
                "message": "The query timed out.",
                "calculation_key": _calculation_key(exp, "m1"),
            }
            error = {**entry, "step": "calculation", "retriable": True, "timestamp": "2026-09-01T10:00:00+00:00"}
            retry = {**entry, "attempt": 1, "max_attempts": 3, "next_retry_at": "2026-09-01T10:05:00+00:00"}
            return self._finished_run(exp, {"m1": error}, {"m1": retry})
        now = timezone.now()
        started_at = {
            "pending": None,
            "in_progress": now - timedelta(minutes=5),
            "completed": now - timedelta(hours=1),
        }[run_status]
        run = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status=run_status,
            metric_uuids=["m1"],
            total_metrics=1,
            query_to=started_at,
            started_at=started_at,
            completed_at=now - timedelta(minutes=5) if run_status == "completed" else None,
        )
        if run_status == "completed":
            assert exp.start_date is not None and started_at is not None
            ExperimentMetricResult.objects.create(
                experiment=exp,
                metric_uuid="m1",
                fingerprint=_recalc_fingerprint(_calculation_key(exp, "m1")),
                query_from=exp.start_date,
                query_to=started_at,
                status="completed",
                result={"ok": True},
            )
        return run

    @parameterized.expand(
        [
            ("pending_run", "pending", None, False, _NOT_STARTED | _NO_LIVE_PROGRESS, _NOT_STARTED | _NO_LIVE_PROGRESS),
            (
                "running_with_live_progress",
                "in_progress",
                [(10, 20)],
                False,
                frozenset({"completed_at"}),
                frozenset({"completed_at"}),
            ),
            (
                "running_when_the_progress_read_fails",
                "in_progress",
                RuntimeError("ClickHouse timeout"),
                False,
                _NO_LIVE_PROGRESS | {"completed_at"},
                _NO_LIVE_PROGRESS | {"completed_at"},
            ),
            ("completed_run", "completed", None, False, _NO_LIVE_PROGRESS | {"active_run"}, _NO_LIVE_PROGRESS),
            ("failed_run", "failed", None, False, _NO_LIVE_PROGRESS | {"active_run"}, _NO_LIVE_PROGRESS),
            ("timeseries_fallback", None, None, True, _NO_LIVE_PROGRESS | {"active_run"}, None),
            (
                "timeseries_fallback_with_active_run",
                "pending",
                None,
                True,
                _NO_LIVE_PROGRESS,
                _NOT_STARTED | _NO_LIVE_PROGRESS,
            ),
        ]
    )
    @time_machine.travel("2026-09-01T12:00:00Z", tick=False)
    def test_run_reads_return_only_their_own_fields(
        self,
        _name: str,
        run_status: str | None,
        live_progress: list[tuple[int, int]] | Exception | None,
        timeseries_point: bool,
        latest_nulls: frozenset[str],
        by_id_nulls: frozenset[str] | None,
    ) -> None:
        # A null field must stay in the response and a field outside the set must stay out of it, because the
        # frontend RecalculationPayload type and the MCP tool descriptions read these shapes.
        exp = self._launched_experiment(flag_key="response-fields")
        if timeseries_point:
            self._store_timeseries_point(exp, "m1", timezone.now() - timedelta(hours=1))
        run = self._run_in_state(exp, run_status) if run_status is not None else None
        sync_execute = "products.experiments.backend.recalculation.query_progress.sync_execute"
        progress_read = (
            mock.patch(sync_execute, side_effect=live_progress)
            if isinstance(live_progress, Exception)
            else mock.patch(sync_execute, return_value=live_progress)
        )

        with progress_read:
            latest = self.client.get(self._latest_url(exp.id))
            by_id = self.client.get(self._by_id_url(exp.id, str(run.id))) if run is not None else None

        assert latest.status_code == status.HTTP_200_OK, latest.content
        assert _fields_and_nulls(latest.json()) == (_LATEST_FIELDS, latest_nulls)
        by_id_fields = None
        if by_id is not None:
            assert by_id.status_code == status.HTTP_200_OK, by_id.content
            by_id_fields = _fields_and_nulls(by_id.json())
        assert by_id_fields == (None if by_id_nulls is None else (_RUN_FIELDS, by_id_nulls))

    def test_post_rejects_server_only_trigger(self):
        exp = self._launched_experiment()
        resp = self.client.post(self._post_url(exp.id), {"trigger": "timeseries_sync"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        assert not ExperimentMetricsRecalculation.objects.filter(experiment=exp).exists()

    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_is_idempotent_returns_200(self, mock_run, mock_connect):
        exp = self._launched_experiment()
        first = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")
        assert first.status_code == status.HTTP_201_CREATED
        second = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")
        assert second.status_code == status.HTTP_200_OK
        assert second.json()["id"] == first.json()["id"]
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 1

    @parameterized.expand(
        [
            ("session_manual", _session_headers, "manual", "completed"),
            ("personal_api_key_window_advancing_trigger", _personal_api_key_headers, "stale_refresh", "completed"),
            ("personal_api_key_retry", _personal_api_key_headers, "manual_retry", "completed"),
            ("personal_api_key_retry_after_failed_run", _personal_api_key_headers, "manual_retry", "failed"),
            ("personal_api_key_manual_after_failed_run", _personal_api_key_headers, "manual", "failed"),
            ("mcp_user_agent_after_failed_run", _personal_api_key_mcp_headers, "manual", "failed"),
        ]
    )
    @mock.patch("products.experiments.backend.organization_flags.feature_enabled_or_false", return_value=True)
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_inside_refresh_window_returns_429_without_a_workflow(
        self,
        _name: str,
        auth_headers: Callable[[APIBaseTest], dict[str, str]],
        trigger: str,
        latest_status: str,
        mock_run,
        mock_connect,
        _mock_flag,
    ):
        exp = self._launched_experiment()
        now = timezone.now()
        ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status=latest_status,
            query_to=now - timedelta(minutes=3),
            completed_at=now - timedelta(minutes=2),
        )

        headers = auth_headers(self)

        resp = self.client.post(self._post_url(exp.id), {"trigger": trigger}, format="json", headers=headers)

        assert resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS, resp.content
        assert resp.json()["code"] == "recalculation_rate_limited"
        assert 170 <= int(resp["Retry-After"]) <= 180
        assert not mock_connect.called
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 1

    @mock.patch("products.experiments.backend.organization_flags.feature_enabled_or_false", return_value=True)
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_manual_from_session_after_failed_run_is_not_rate_limited(self, mock_run, mock_connect, _mock_flag):
        exp = self._launched_experiment()
        now = timezone.now()
        ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status="failed",
            query_to=now - timedelta(minutes=3),
            completed_at=now - timedelta(minutes=2),
        )

        resp = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")

        assert resp.status_code == status.HTTP_201_CREATED, resp.content

    @parameterized.expand(
        [
            ("personal_api_key", _personal_api_key_headers, status.HTTP_429_TOO_MANY_REQUESTS),
            ("mcp_user_agent", _personal_api_key_mcp_headers, status.HTTP_429_TOO_MANY_REQUESTS),
            ("session", _session_headers, status.HTTP_201_CREATED),
        ]
    )
    @mock.patch(_BUDGET, Budget(burst=1, per_hour=1))
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_over_the_organization_budget(
        self,
        _name: str,
        auth_headers: Callable[[APIBaseTest], dict[str, str]],
        expected_status: int,
        mock_run,
        mock_connect,
    ):
        first, second = self._launched_experiment("budget-a"), self._launched_experiment("budget-b")
        headers = auth_headers(self)

        assert self._post_manual(first, headers).status_code == status.HTTP_201_CREATED
        resp = self._post_manual(second, headers)

        assert resp.status_code == expected_status, resp.content
        if expected_status == status.HTTP_429_TOO_MANY_REQUESTS:
            assert resp.json()["code"] == "recalculation_budget_exhausted"
            assert 3590 <= int(resp["Retry-After"]) <= 3600
            assert not ExperimentMetricsRecalculation.objects.filter(experiment=second).exists()

    @parameterized.expand(
        [
            ("reused_active_run", "reuse", status.HTTP_201_CREATED),
            ("workflow_start_failure", "start_failure", status.HTTP_201_CREATED),
            ("admission_failure", "admission_failure", status.HTTP_201_CREATED),
            ("start_accepted_then_timed_out", "accepted_then_timed_out", status.HTTP_429_TOO_MANY_REQUESTS),
        ]
    )
    @mock.patch(_BUDGET, Budget(burst=1, per_hour=1))
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_charges_the_organization_budget_only_for_work_a_workflow_does(
        self, _name: str, case: str, expected_second_status: int, mock_run, mock_connect
    ):
        first, second = self._launched_experiment("budget-a"), self._launched_experiment("budget-b")
        headers = _personal_api_key_headers(self)

        def accept_then_time_out(*args, **kwargs):
            ExperimentMetricsRecalculation.objects.filter(experiment=first).update(
                status=ExperimentMetricsRecalculation.Status.IN_PROGRESS, query_to=timezone.now()
            )
            raise TimeoutError("response deadline exceeded")

        if case == "reuse":
            ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=first, status="pending")
            assert self._post_manual(first, headers).status_code == status.HTTP_200_OK
        else:
            if case == "start_failure":
                mock_connect.side_effect = RuntimeError("temporal down")
            elif case == "accepted_then_timed_out":
                mock_run.side_effect = accept_then_time_out
            payload_failure = (
                mock.patch(
                    "products.experiments.backend.recalculation.admission.payloads.build_job_payload",
                    side_effect=RuntimeError("payload failed"),
                )
                if case == "admission_failure"
                else contextlib.nullcontext()
            )
            with payload_failure, mock.patch("posthog.exceptions.capture_exception", return_value=None):
                assert self._post_manual(first, headers).status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            mock_connect.side_effect = mock_run.side_effect = None

        assert self._post_manual(second, headers).status_code == expected_second_status

    @mock.patch(
        "products.experiments.backend.recalculation.rate_limit.consume",
        return_value=BucketUnavailable(error="redis down"),
    )
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_starts_the_run_when_the_organization_budget_is_unavailable(self, mock_run, mock_connect, _consume):
        exp = self._launched_experiment()

        resp = self._post_manual(exp, _personal_api_key_headers(self))

        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        assert mock_connect.called

    @parameterized.expand(
        [
            ("instance_no_active_run", "instance", False),
            ("instance_active_run", "instance", True),
            ("team_no_active_run", "team", False),
            ("team_active_run", "team", True),
        ]
    )
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_while_recalculation_is_paused(self, _name, paused_for, has_active_run, mock_run, mock_connect):
        exp = self._launched_experiment()
        active = (
            ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="pending")
            if has_active_run
            else None
        )

        with pause_recalculations(paused_for, self.team.id):
            resp = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")

        if active is not None:
            assert resp.status_code == status.HTTP_200_OK, resp.content
            assert resp.json()["id"] == str(active.id)
        else:
            assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.content
            assert resp.json()["code"] == "recalculation_paused"
            assert resp["Retry-After"] == "60"
        assert not mock_connect.called
        assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == int(has_active_run)

    @mock.patch(
        "products.experiments.backend.organization_flags.feature_enabled_or_false",
        side_effect=lambda key, *args, **kwargs: key == RECALCULATION_AGE_LIMIT_FEATURE_FLAG,
    )
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_for_old_experiment_rejects_without_a_workflow_and_keeps_earlier_results(
        self, mock_run, mock_connect, _mock_flag
    ):
        exp = self._launched_experiment()
        exp.start_date = timezone.now() - timedelta(days=200)
        exp.save()
        previous_window = timezone.now() - timedelta(days=1)
        ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            metric_uuids=["m1"],
            status="completed",
            query_to=previous_window,
            completed_at=previous_window,
        )
        ExperimentMetricResult.objects.create(
            experiment=exp,
            metric_uuid="m1",
            fingerprint=_recalc_fingerprint(_calculation_key(exp, "m1")),
            query_from=exp.start_date,
            query_to=previous_window,
            status="completed",
            result={"ok": True},
        )

        resp = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")

        assert resp.status_code == status.HTTP_201_CREATED, resp.content
        body = resp.json()
        assert body["status"] == "failed"
        assert body["is_existing"] is False
        assert body["metric_errors"]["m1"]["error_type"] == "recalculation_window_too_long"
        assert not mock_connect.called

        latest = self.client.get(self._latest_url(exp.id)).json()
        assert latest["id"] == body["id"]
        assert latest["metric_errors"]["m1"]["error_type"] == "recalculation_window_too_long"
        assert [(r["metric_uuid"], r["result"]) for r in latest["results"]] == [("m1", {"ok": True})]
        assert (latest["completed_metrics"], latest["failed_metrics"]) == (1, 0)
        assert latest["exceeds_recalculation_age_limit"] is True

    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_rejects_unlaunched_experiment(self, mock_run, mock_connect):
        exp = Experiment.objects.create(
            team=self.team, created_by=self.user, feature_flag=self._flag("unlaunched"), name="draft"
        )
        resp = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_marks_failed_when_workflow_start_errors(self, mock_run, mock_connect):
        # When the workflow start fails, the view marks the freshly-created row FAILED then re-raises.
        # The DRF test client converts the exception into a 500 response rather than propagating it.
        transport_error = ConnectionError("bridge down")

        def fail_connect() -> None:
            # Like the Temporal client, which raises its own error while it handles a transport error.
            try:
                raise transport_error
            except ConnectionError:
                raise RuntimeError("temporal down")

        mock_connect.side_effect = fail_connect
        exp = self._launched_experiment()
        with mock.patch("posthog.exceptions.capture_exception", return_value=None) as reported:
            resp = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")
        assert resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        row = ExperimentMetricsRecalculation.objects.get(experiment=exp)
        assert row.status == ExperimentMetricsRecalculation.Status.FAILED
        # Error tracking reports the dispatch error's own type and exception chain.
        reported_error = reported.call_args.args[0]
        assert type(reported_error) is RuntimeError
        assert reported_error.__context__ is transport_error

    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.asyncio.run")
    def test_post_rollback_spares_row_already_started_by_workflow(self, mock_run, mock_connect):
        # start_workflow can raise after Temporal accepted the start (RPC failure on the response leg).
        # By then the worker may have run mark_started; flipping that row to FAILED would release the
        # per-experiment uniqueness constraint and let a retry launch a second concurrent workflow.
        exp = self._launched_experiment()

        def _start_lands_then_rpc_fails(*args, **kwargs):
            ExperimentMetricsRecalculation.objects.filter(experiment=exp).update(
                status=ExperimentMetricsRecalculation.Status.IN_PROGRESS,
                started_at=datetime(2026, 1, 2, tzinfo=UTC),
                query_to=datetime(2026, 1, 2, tzinfo=UTC),
            )
            raise RuntimeError("deadline exceeded")

        mock_run.side_effect = _start_lands_then_rpc_fails
        resp = self.client.post(self._post_url(exp.id), {"trigger": "manual"}, format="json")
        assert resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        row = ExperimentMetricsRecalculation.objects.get(experiment=exp)
        assert row.status == ExperimentMetricsRecalculation.Status.IN_PROGRESS

    # ------------------------------------------------------------------
    # GET /metrics_recalculation/latest/
    # ------------------------------------------------------------------

    def test_get_latest_combines_terminal_results_with_active_run(self):
        # Reload while recalculating: the payload is the latest terminal run's results, with the executing
        # run's id + status alongside so the client resumes polling without losing what's on screen.
        exp = self._launched_experiment()
        done = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="completed")
        active = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="pending")
        resp = self.client.get(self._latest_url(exp.id))
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        assert body["id"] == str(done.id)
        assert body["status"] == "completed"
        assert body["active_run"] == {"id": str(active.id), "status": "pending"}

    def test_get_latest_returns_active_run_when_no_terminal_exists(self):
        # First-ever run still executing: no terminal results, but the client still needs an id to poll.
        exp = self._launched_experiment()
        active = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="pending")
        resp = self.client.get(self._latest_url(exp.id))
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        assert body["id"] == str(active.id)
        assert body["status"] == "pending"
        assert body["active_run"] == {"id": str(active.id), "status": "pending"}

    @parameterized.expand(
        [
            # name, active key version, key family of each row, expected configuration status of each result
            ("current_keys", 1, ("current", "current"), ("current", "current")),
            # A run under the other key version. On page load the frontend starts a run when a completed
            # run leaves a metric uncovered, so those rows must cover every metric of it.
            ("run_under_the_other_key_version", 1, ("other_version", "other_version"), ("current", "current")),
            ("run_partly_recomputed_under_the_current_key", 1, ("other_version", "current"), ("current", "current")),
            ("version_1_run_after_activation", 2, ("other_version", "other_version"), ("unknown", "unknown")),
            ("run_partly_recomputed_after_activation", 2, ("other_version", "current"), ("unknown", "current")),
        ]
    )
    def test_get_latest_returns_most_recent_completed_with_results(
        self,
        _name: str,
        key_version: int,
        key_families: tuple[str, str],
        expected_statuses: tuple[str, str],
    ) -> None:
        with patch_calculation_key_version(key_version):
            self._assert_latest_returns_the_run_rows(key_families, expected_statuses)

    def _assert_latest_returns_the_run_rows(
        self, key_families: tuple[str, str], expected_statuses: tuple[str, str]
    ) -> None:
        exp = self._launched_experiment()
        exp.metrics = [_mean_metric("m1"), _mean_metric("m2")]
        exp.save()
        recalc = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            metric_uuids=["m1", "m2"],
            total_metrics=2,
            status="completed",
            query_to=datetime(2026, 6, 1, tzinfo=UTC),
            completed_at=timezone.now() - timedelta(minutes=5),
        )
        # Narrow nullable fields populated above. _launched_experiment always sets start_date,
        # and we just set query_to on the recalc above.
        assert exp.start_date is not None
        assert recalc.query_to is not None
        for metric_uuid, family in zip(("m1", "m2"), key_families):
            ExperimentMetricResult.objects.create(
                experiment=exp,
                metric_uuid=metric_uuid,
                fingerprint=_recalc_fingerprint(
                    _calculation_key(exp, metric_uuid, other_version=family == "other_version")
                ),
                query_from=exp.start_date,
                query_to=recalc.query_to,
                status="completed",
                result={"ok": metric_uuid},
            )

        resp = self.client.get(self._latest_url(exp.id))
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        assert body["id"] == str(recalc.id)
        assert body["status"] == "completed"
        assert body["completed_metrics"] + body["failed_metrics"] == body["total_metrics"] == 2
        assert [(result["metric_uuid"], result["result"]) for result in body["results"]] == [
            ("m1", {"ok": "m1"}),
            ("m2", {"ok": "m2"}),
        ]
        assert tuple(result["configuration_status"] for result in body["results"]) == expected_statuses
        # The generated API type requires these keys, so an unset value is null, not a missing key.
        assert body["active_run"] is None
        assert body["rows_read"] is None
        assert body["estimated_rows_total"] is None

    # ------------------------------------------------------------------
    # GET /metrics_recalculation/{id}/
    # ------------------------------------------------------------------

    @parameterized.expand(
        [
            ("pending", "pending"),
            ("in_progress", "in_progress"),
            ("completed", "completed"),
            ("failed", "failed"),
        ]
    )
    def test_get_by_id_returns_run_of_any_status(self, name: str, run_status: str):
        exp = self._launched_experiment(flag_key=f"by-id-{name}")
        row = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status=run_status)
        resp = self.client.get(self._by_id_url(exp.id, str(row.id)))
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["status"] == run_status
        assert resp.json()["id"] == str(row.id)

    def _warehouse_native_experiment(self, flag_key: str) -> Experiment:
        connection = ExternalDataSource.objects.create(
            team=self.team,
            source_id="bigquery",
            source_type="BigQuery",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        exp = self._launched_experiment(flag_key=flag_key)
        exp.exposure_criteria = {
            "exposure_config": {
                "kind": "ExperimentWarehouseNativeExposureConfig",
                "connection_id": str(connection.id),
                "query": "SELECT customer_id AS entity_id, variant, exposed_at AS timestamp FROM exposures",
                "unit": {"unit_type": "customer", "id_namespace": "crm"},
            }
        }
        exp.metrics = [
            {
                "uuid": "m1",
                "kind": "ExperimentMetric",
                "metric_type": "mean",
                "source": {
                    "kind": "ExperimentWarehouseNativeNode",
                    "connection_id": str(connection.id),
                    "query": "SELECT customer_id AS entity_id, paid_at AS timestamp, amount FROM payments",
                    "unit": {"unit_type": "customer", "id_namespace": "crm"},
                    "math": "total",
                },
            }
        ]
        exp.save()
        return exp

    def _remove_connection_access(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.MEMBER
        )
        AccessControl.objects.create(team=self.team, resource="external_data_source", access_level="none")

    def test_get_refuses_a_warehouse_native_run_to_a_member_without_connection_access(self):
        exp = self._warehouse_native_experiment(flag_key="warehouse-native")
        row = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="completed")

        with mock.patch(
            "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled", return_value=True
        ):
            assert self.client.get(self._by_id_url(exp.id, str(row.id))).status_code == status.HTTP_200_OK

            # The stored totals came from the warehouse. A member who may not read the connection gets no run.
            self._remove_connection_access()

            denied = self.client.get(self._by_id_url(exp.id, str(row.id)))
            assert denied.status_code == status.HTTP_403_FORBIDDEN
            assert self.client.get(self._latest_url(exp.id)).status_code == status.HTTP_403_FORBIDDEN
            # The cold-start fallback reads the experiment again. An exposure change that lands after the view loaded
            # the experiment must not serve warehouse totals, so the check runs on the instance the fallback reads.
            fallback = self._warehouse_native_experiment(flag_key="warehouse-native-fallback")
            self._store_timeseries_point(fallback, "m1", timezone.now() - timedelta(hours=1))
            stale = Experiment.objects.get(id=fallback.id)
            stale.exposure_criteria = None
            with mock.patch.object(EnterpriseExperimentsViewSet, "get_object", return_value=stale):
                fallback_latest = self.client.get(self._latest_url(fallback.id))
            assert fallback_latest.status_code == status.HTTP_403_FORBIDDEN
            assert fallback_latest.json() == denied.json()
            running_time = self.client.get(f"/api/projects/{self.team.id}/experiments/{exp.id}/running_time_target/")
            assert running_time.status_code == status.HTTP_403_FORBIDDEN
            timeseries_results = self.client.get(
                f"/api/projects/{self.team.id}/experiments/{exp.id}/timeseries_results/?metric_uuid=m1"
            )
            assert timeseries_results.status_code == status.HTTP_403_FORBIDDEN
            health = self.client.get(f"/api/projects/{self.team.id}/experiments/{exp.id}/health/")
            assert health.status_code == status.HTTP_403_FORBIDDEN
            # Nor may that member start a run, which would query the warehouse with no user.
            recalculation = self.client.post(self._post_url(exp.id), {"trigger": "manual"})
            assert recalculation.status_code == status.HTTP_400_BAD_REQUEST
            assert "do not have access" in recalculation.json()["detail"]
            timeseries = self.client.post(
                f"/api/projects/{self.team.id}/experiments/{exp.id}/recalculate_timeseries/",
                {"metric": {"uuid": "m1"}},
                format="json",
            )
            assert timeseries.status_code == status.HTTP_400_BAD_REQUEST
            assert ExperimentMetricsRecalculation.objects.filter(experiment=exp).count() == 1

    def _fail_metric_in_warehouse(
        self, exp: Experiment, run: ExperimentMetricsRecalculation, error: Exception, *, is_final_attempt: bool
    ) -> None:
        assert run.query_to is not None
        with (
            mock.patch("products.experiments.backend.temporal.recalculation.calculation.close_old_connections"),
            mock.patch(
                "products.experiments.backend.temporal.recalculation.calculation.ExperimentQueryRunner"
            ) as runner,
        ):
            runner.return_value.exposures_path = None
            runner.return_value.run.side_effect = error
            with self.assertRaises(Exception):
                _calculate_experiment_metric_for_recalculation_sync(
                    exp.id, "m1", str(run.id), run.query_to.isoformat(), is_final_attempt=is_final_attempt
                )

    def test_run_reads_serve_errors_and_retries_of_the_current_metric_config_only(self):
        exp = self._warehouse_native_experiment(flag_key="moved-off-warehouse")
        warehouse_error = "Not found: Table acme-prod:billing.payments_eu was not found in location EU"
        finished = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status="in_progress",
            metric_uuids=["m1"],
            total_metrics=1,
            query_to=timezone.now() - timedelta(hours=2),
            started_at=timezone.now() - timedelta(hours=2),
        )
        self._fail_metric_in_warehouse(exp, finished, ExposedHogQLError(warehouse_error), is_final_attempt=True)
        ExperimentMetricsRecalculation.objects.filter(id=finished.id).update(
            status="completed", completed_at=timezone.now() - timedelta(hours=1)
        )
        running = ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status="in_progress",
            metric_uuids=["m1"],
            total_metrics=1,
            query_to=timezone.now() - timedelta(minutes=5),
            started_at=timezone.now() - timedelta(minutes=5),
        )
        self._fail_metric_in_warehouse(exp, running, RuntimeError(warehouse_error), is_final_attempt=False)

        with mock.patch(
            "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled", return_value=True
        ):
            finished_body = self.client.get(self._by_id_url(exp.id, str(finished.id))).json()
            running_body = self.client.get(self._by_id_url(exp.id, str(running.id))).json()
        assert warehouse_error in finished_body["metric_errors"]["m1"]["message"]
        assert "calculation_key" not in finished_body["metric_errors"]["m1"]
        assert finished_body["failed_metrics"] == 1
        assert list(running_body["metric_retries"]) == ["m1"]

        exp.exposure_criteria = None
        exp.metrics = [_mean_metric("m1")]
        exp.save()
        self._remove_connection_access()

        finished_by_id = self.client.get(self._by_id_url(exp.id, str(finished.id)))
        latest = self.client.get(self._latest_url(exp.id))
        running_by_id = self.client.get(self._by_id_url(exp.id, str(running.id)))
        health = self.client.get(f"/api/projects/{self.team.id}/experiments/{exp.id}/health/")
        for response in (finished_by_id, latest, running_by_id, health):
            assert response.status_code == status.HTTP_200_OK, response.content
            assert "payments_eu" not in response.content.decode()
        for body in (finished_by_id.json(), latest.json()):
            assert body["id"] == str(finished.id)
            assert (body["metric_errors"], body["failed_metrics"]) == ({}, 0)
        assert running_by_id.json()["metric_retries"] == {}
        assert "metric_calculation_failed" not in {finding["code"] for finding in health.json()["findings"]}

    def _finished_run(
        self, exp: Experiment, metric_errors: dict, metric_retries: dict | None = None
    ) -> ExperimentMetricsRecalculation:
        return ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            status="failed",
            metric_uuids=["m1"],
            total_metrics=1,
            query_to=timezone.now() - timedelta(hours=1),
            started_at=timezone.now() - timedelta(hours=1),
            completed_at=timezone.now() - timedelta(minutes=30),
            metric_errors=metric_errors,
            metric_retries=metric_retries or {},
        )

    def test_run_reads_hide_the_message_of_an_entry_without_a_calculation_key(self):
        exp = self._launched_experiment(flag_key="entry-without-key")
        warehouse_error = "Not found: Table acme-prod:billing.payments_eu was not found in location EU"
        error = {
            "step": "calculation",
            # The health check quotes the text of a validation error in this stored form.
            "message": f"[ErrorDetail(string='{warehouse_error}', code='invalid')]",
            "error_type": "validation_error",
            "retriable": False,
            "timestamp": "2026-11-01T10:00:00+00:00",
            "exposures_path": "direct_scan",
        }
        retry = {
            "attempt": 1,
            "max_attempts": 3,
            "error_type": "server_error",
            "message": warehouse_error,
            "next_retry_at": "2026-11-01T10:05:00+00:00",
        }
        run = self._finished_run(exp, {"m1": error}, {"m1": retry})

        by_id = self.client.get(self._by_id_url(exp.id, str(run.id)))
        latest = self.client.get(self._latest_url(exp.id))
        health = self.client.get(f"/api/projects/{self.team.id}/experiments/{exp.id}/health/")

        for response in (by_id, latest, health):
            assert response.status_code == status.HTTP_200_OK, response.content
            assert "payments_eu" not in response.content.decode()
        for body in (by_id.json(), latest.json()):
            assert body["id"] == str(run.id)
            assert body["metric_errors"] == {"m1": {**error, "message": RUN_ENTRY_HIDDEN_MESSAGE}}
            assert body["failed_metrics"] == 1
        assert by_id.json()["metric_retries"] == {"m1": {**retry, "message": RUN_ENTRY_HIDDEN_MESSAGE}}
        assert "metric_calculation_failed" in {finding["code"] for finding in health.json()["findings"]}

    @parameterized.expand(
        [
            (
                "rejected_request",
                "request",
                "recalculation_window_too_long",
                RECALCULATION_WINDOW_TOO_LONG_MESSAGE,
                {},
            ),
            (
                "metric_not_found",
                "discovery",
                "validation_error",
                "Metric m1 not found in experiment 1",
                {"calculation_key": None},
            ),
            ("statistics_error", "calculation", "insufficient_data", "Sample size must be positive", {}),
        ]
    )
    def test_run_reads_keep_the_fixed_text_of_an_entry_without_a_calculation_key(
        self, _name: str, step: str, error_type: str, message: str, stored_key: dict
    ):
        exp = self._launched_experiment(flag_key="fixed-text-entry")
        error = {
            "step": step,
            "message": message,
            "error_type": error_type,
            "retriable": False,
            "timestamp": "2026-11-01T10:00:00+00:00",
        }
        run = self._finished_run(exp, {"m1": {**error, **stored_key}})

        body = self.client.get(self._by_id_url(exp.id, str(run.id))).json()

        assert (body["metric_errors"], body["failed_metrics"]) == ({"m1": error}, 1)

    @parameterized.expand(
        [
            ("key_of_the_other_key_version", "purchase", True),
            ("key_of_an_earlier_metric_definition", "checkout", False),
        ]
    )
    def test_run_reads_serve_a_keyed_entry_while_the_current_config_gives_its_key(
        self, _name: str, current_event: str, served: bool
    ):
        exp = self._launched_experiment(flag_key="keyed-entry")
        error = {
            "step": "calculation",
            "message": "The query timed out.",
            "error_type": "timeout",
            "retriable": True,
            "timestamp": "2026-11-01T10:00:00+00:00",
        }
        run = self._finished_run(
            exp, {"m1": {**error, "calculation_key": _calculation_key(exp, "m1", other_version=True)}}
        )
        exp.metrics = [{**_mean_metric("m1"), "source": {"kind": "EventsNode", "event": current_event}}]
        exp.save()

        body = self.client.get(self._by_id_url(exp.id, str(run.id))).json()

        assert (body["metric_errors"], body["failed_metrics"]) == (({"m1": error}, 1) if served else ({}, 0))

    def test_get_by_id_404_for_unknown_id(self):
        exp = self._launched_experiment()
        resp = self.client.get(self._by_id_url(exp.id, "00000000-0000-0000-0000-000000000001"))
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_get_by_id_404_for_other_experiment_id(self):
        exp = self._launched_experiment(flag_key="by-id-mine")
        other = self._launched_experiment(flag_key="by-id-other")
        row = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=other, status="completed")
        resp = self.client.get(self._by_id_url(exp.id, str(row.id)))
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    # ------------------------------------------------------------------
    # GET /metrics_recalculation/latest/ — timeseries cold-start fallback
    # ------------------------------------------------------------------

    def _store_timeseries_point(
        self, exp: Experiment, metric_uuid: str, query_to: datetime, *, other_version: bool = False
    ) -> None:
        assert exp.start_date is not None
        ExperimentMetricResult.objects.create(
            experiment=exp,
            metric_uuid=metric_uuid,
            fingerprint=_calculation_key(exp, metric_uuid, other_version=other_version),
            query_from=exp.start_date,
            query_to=query_to,
            status="completed",
            result={"ok": True},
        )

    @parameterized.expand([("current_point", False), ("point_under_the_other_key_version", True)])
    @time_machine.travel("2026-09-01T12:00:00Z", tick=False)
    def test_get_latest_returns_timeseries_fallback_on_cold_start(self, _name: str, other_version: bool) -> None:
        # No real recalc row, but a completed timeseries point exists → 200 with source=timeseries_fallback.
        # The frontend starts a cold run for any metric the fallback leaves out, so a version 1 point must cover it.
        exp = self._launched_experiment(flag_key="ts-fallback")
        self._store_timeseries_point(exp, "m1", timezone.now() - timedelta(hours=1), other_version=other_version)

        resp = self.client.get(self._latest_url(exp.id))
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        assert body["result_source"] == "timeseries_fallback"
        # The latest response type declares metric_retries; the fallback has no run, so it reports none.
        assert body["metric_retries"] == {}
        assert body["status"] == "completed"
        assert body["completed_metrics"] == body["total_metrics"] == 1
        assert [result["result"] for result in body["results"]] == [{"ok": True}]

    @time_machine.travel("2026-09-01T12:00:00Z", tick=False)
    def test_get_latest_prefers_timeseries_fallback_over_first_active_run(self):
        # Reload during the first-ever run: the pending run has no results yet, so returning it would blank
        # out the timeseries data on screen. The fallback keeps the results visible while active_run rides
        # along so the client still polls the executing run.
        exp = self._launched_experiment(flag_key="ts-fallback-active")
        self._store_timeseries_point(exp, "m1", timezone.now() - timedelta(hours=1))
        active = ExperimentMetricsRecalculation.objects.create(team=self.team, experiment=exp, status="pending")

        resp = self.client.get(self._latest_url(exp.id))
        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        assert body["result_source"] == "timeseries_fallback"
        assert body["results"][0]["result"] == {"ok": True}
        assert body["active_run"] == {"id": str(active.id), "status": "pending"}

    def test_get_latest_still_404_when_no_recalc_and_no_timeseries(self):
        exp = self._launched_experiment(flag_key="ts-empty")
        resp = self.client.get(self._latest_url(exp.id))
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    @time_machine.travel("2026-09-01T12:00:00Z", tick=False)
    @mock.patch("products.experiments.backend.temporal.recalculation.dispatch.sync_connect")
    def test_get_latest_fallback_does_not_start_a_workflow(self, mock_connect):
        # GET stays a pure read: the fallback path must never connect to Temporal.
        exp = self._launched_experiment(flag_key="ts-pure-read")
        self._store_timeseries_point(exp, "m1", timezone.now() - timedelta(hours=1))

        resp = self.client.get(self._latest_url(exp.id))
        assert resp.status_code == status.HTTP_200_OK
        assert not mock_connect.called
