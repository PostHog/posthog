import json
import uuid
import datetime
from typing import Any

from posthog.test.base import ClickhouseTestMixin, snapshot_clickhouse_queries
from unittest.mock import MagicMock, patch

from django.db import transaction
from django.test import SimpleTestCase, TestCase

from parameterized import parameterized
from structlog.testing import capture_logs

from posthog.schema import ClickhouseQueryProgress, QueryStatus

from posthog.hogql.constants import DEFAULT_POSTHOG_AI_RETURNED_ROWS
from posthog.hogql.errors import ExposedHogQLError, QueryError

from posthog.api_queries_budget import QueryCost, record_request_query_cost
from posthog.clickhouse.client import (
    execute_async as client,
    sync_execute,
)
from posthog.clickhouse.client.async_task_chain import execute_task_chain, task_chain_context
from posthog.clickhouse.client.execute_async import QueryNotFoundError, QueryStatusManager, execute_process_query
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.query_tagging import get_query_tags, tag_queries, tags_context
from posthog.constants import AvailableFeature
from posthog.direct_query_cancellation import (
    build_direct_query_cancellation_token,
    is_direct_query_cancellation_requested,
)
from posthog.errors import CHQueryErrorS3FileChangedDuringRead, ExposedCHQueryError, InternalCHQueryError
from posthog.exceptions import ClickHouseAtCapacity, ClickHouseQueryMemoryLimitExceeded, QueryRanConcurrently
from posthog.logging.exceptions import add_otel_exception_attributes
from posthog.models import Organization, Team
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.user import User
from posthog.redis import get_client
from posthog.shared_link_user import SharedLinkUser


def _exposed_from(cause: Exception, message: str) -> ExposedHogQLError:
    error = ExposedHogQLError(message)
    error.__cause__ = cause
    return error


def build_query(sql):
    return {
        "kind": "HogQLQuery",
        "query": sql,
    }


ZERO_PROGRESS = {
    "bytes_read": 0,
    "rows_read": 0,
    "estimated_rows_total": 0,
    "time_elapsed": 0,
    "active_cpu_time": 0,
}


class TestQueryStatusManager(SimpleTestCase):
    def setUp(self):
        super().setUp()
        get_client().flushall()
        self.query_id = "550e8400-e29b-41d4-a716-446655440000"
        self.team_id = 12345
        self.query_status = QueryStatus(id=self.query_id, team_id=self.team_id)
        self.manager = QueryStatusManager(self.query_id, self.team_id)

    def test_is_empty(self):
        self.assertRaises(QueryNotFoundError, lambda: self.manager.get_query_status(True))

    def test_no_status(self):
        self.manager.store_query_status(self.query_status)
        self.query_status.query_progress = ClickhouseQueryProgress(**ZERO_PROGRESS)
        self.query_status.expiration_time = None  # We don't care about expiration time in this test
        self.assertEqual(self.manager.get_query_status(True), self.query_status)

    @parameterized.expand(
        [
            (ClickHouseAtCapacity, 5, "clickhouse_at_capacity"),
            (ConcurrencyLimitExceeded, 11, "clickhouse_at_capacity"),
            (QueryRanConcurrently, 11, "query_ran_concurrently"),
            (RuntimeError, 1, None),
        ]
    )
    def test_process_query_task_on_failure_marks_status_errored(self, error_type, attempts, error_code):
        from posthog.tasks.tasks import process_query_task

        self.manager.store_query_status(self.query_status)

        with (
            patch("posthog.clickhouse.client.execute_process_query", side_effect=error_type()) as execute,
            patch.dict(process_query_task.app.conf.changes, task_eager_propagates=False),
        ):
            task_result = process_query_task.apply(
                args=(self.team_id, None, self.query_id, build_query("SELECT 1"), {}, False), throw=False
            )

        self.assertTrue(task_result.failed())
        self.assertIsInstance(task_result.result, error_type)
        self.assertEqual(execute.call_count, attempts)

        result = self.manager.get_query_status()
        self.assertTrue(result.complete)
        self.assertTrue(result.error)
        self.assertEqual(result.error_message, getattr(error_type, "default_detail", None))
        self.assertEqual(result.error_code, error_code)
        self.assertIsNotNone(result.end_time)

    @parameterized.expand([0, 1, 2, 3, 4])
    def test_process_query_task_recovers_from_capacity_errors(self, failures):
        from posthog.tasks.tasks import process_query_task

        error = ClickHouseAtCapacity()
        with (
            patch(
                "posthog.clickhouse.client.execute_process_query", side_effect=[error] * failures + [None]
            ) as execute,
            patch.dict(process_query_task.app.conf.changes, task_eager_propagates=False),
            patch.object(process_query_task, "retry", wraps=process_query_task.retry) as retry,
        ):
            result = process_query_task.apply(
                args=(self.team_id, None, self.query_id, build_query("SELECT 1"), {}, False), throw=False
            )

        self.assertTrue(result.successful())
        self.assertEqual(execute.call_count, failures + 1)
        self.assertEqual([call.kwargs["countdown"] for call in retry.call_args_list], [error.wait] * failures)

    def test_process_query_task_ignores_tags_from_a_newer_release(self):
        from posthog.tasks.tasks import process_query_task

        with (
            patch("posthog.clickhouse.client.execute_process_query") as execute,
            patch.dict(process_query_task.app.conf.changes, task_eager_propagates=False),
        ):
            result = process_query_task.apply(
                args=(
                    self.team_id,
                    None,
                    self.query_id,
                    build_query("SELECT 1"),
                    {"tag_from_a_newer_release": "x", "dashboard_id": 7},
                    False,
                ),
                throw=False,
            )

        self.assertTrue(result.successful())
        execute.assert_called_once()

    @parameterized.expand([False, True])
    def test_process_query_task_respects_team_concurrency_limit(self, keyword_args):
        from posthog.tasks.tasks import process_query_task

        self.manager.store_query_status(self.query_status)
        expires_at = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=5)).timestamp()
        get_client().zadd(
            f"celery_running_tasks:{process_query_task.name}:{self.team_id}",
            {f"occupied-{i}": expires_at for i in range(10)},
        )
        arguments = {
            "team_id": self.team_id,
            "user_id": None,
            "query_id": self.query_id,
            "query_json": build_query("SELECT 1"),
            "query_tags": {},
            "is_query_service": False,
        }
        with (
            patch("posthog.clickhouse.client.execute_process_query") as execute,
            patch.dict(process_query_task.app.conf.changes, task_eager_propagates=False),
        ):
            result = process_query_task.apply(
                **({"kwargs": arguments} if keyword_args else {"args": tuple(arguments.values())}), throw=False
            )

        self.assertTrue(result.failed())
        self.assertIsInstance(result.result, ConcurrencyLimitExceeded)
        execute.assert_not_called()
        self.assertTrue(self.manager.get_query_status().complete)

    def test_process_query_task_keeps_the_browser_session_of_the_request(self):
        from posthog.tasks.tasks import process_query_task

        self.manager.store_query_status(self.query_status)
        with tags_context(browser_session=True):
            request_tags = get_query_tags().model_dump()
        sessions_at_execution: list[bool | None] = []
        with (
            patch(
                "posthog.clickhouse.client.execute_process_query",
                side_effect=lambda **_: sessions_at_execution.append(get_query_tags().browser_session),
            ),
            patch.dict(process_query_task.app.conf.changes, task_eager_propagates=False),
        ):
            result = process_query_task.apply(
                args=(self.team_id, None, self.query_id, build_query("SELECT 1"), request_tags, False), throw=False
            )

        self.assertTrue(result.successful())
        self.assertEqual(sessions_at_execution, [True])

    def test_store_clickhouse_query_progress(self):
        query_status = {f"{self.team_id}_{self.query_id}_1": {"progress": 1234}}
        self.manager._store_clickhouse_query_progress_dict(query_status)
        self.assertEqual(self.manager._get_clickhouse_query_progress_dict(), query_status)

    def test_bad_progress(self):
        self.manager.store_query_status(self.query_status)
        query_status = {f"{self.team_id}_{self.query_id}_1": {"progress": "a"}}
        self.manager._store_clickhouse_query_progress_dict(query_status)
        self.query_status.expiration_time = None  # We don't care about expiration time in this test
        self.assertEqual(self.manager.get_query_status(True), self.query_status)

    @patch("posthog.clickhouse.cancel.cancel_query_on_cluster")
    @patch("posthog.clickhouse.client.execute_async.celery.app.control.revoke")
    def test_cancel_query_signals_a_running_direct_query(
        self, revoke: MagicMock, cancel_query_on_cluster: MagicMock
    ) -> None:
        task_id = str(uuid.uuid4())
        self.query_status.task_id = task_id
        self.manager.store_query_status(self.query_status)

        client.cancel_query(self.team_id, self.query_id)

        cancellation_token = build_direct_query_cancellation_token(self.query_id, task_id)
        self.assertTrue(is_direct_query_cancellation_requested(self.team_id, cancellation_token))
        revoke.assert_called_once_with(task_id)
        cancel_query_on_cluster.assert_called_once_with(self.team_id, self.query_id)

    def test_update_clickhouse_query_progresses(self):
        self.manager.store_query_status(self.query_status)

        query_id_1 = f"{self.team_id}_{self.query_id}_1"
        query_id_2 = f"{self.team_id}_{self.query_id}_2"
        query_id_3 = f"{self.team_id}_{self.query_id}_3"
        query_progress_dict = {
            query_id_1: {**ZERO_PROGRESS, "bytes_read": 1},
            query_id_2: {**ZERO_PROGRESS, "bytes_read": 2},
        }

        self.manager._store_clickhouse_query_progress_dict(query_progress_dict)
        self.manager.update_clickhouse_query_progresses(
            [
                {
                    **ZERO_PROGRESS,
                    "bytes_read": 10,
                    "initial_query_id": query_id_2,
                    "query_id": query_id_2,
                },
                {**ZERO_PROGRESS, "bytes_read": 20, "initial_query_id": query_id_2, "query_id": query_id_3},
            ]
        )

        self.query_status.query_progress = ClickhouseQueryProgress(**{**ZERO_PROGRESS, "bytes_read": 31})

        self.query_status.expiration_time = None  # We don't care about expiration time in this test
        self.assertEqual(self.manager.get_query_status(show_progress=True), self.query_status)


class TestAsyncTaskChain(SimpleTestCase):
    @patch("posthog.clickhouse.client.async_task_chain.uuid.uuid4")
    @patch("posthog.clickhouse.client.async_task_chain.chain")
    def test_persists_each_task_identity_before_dispatch(self, chain_mock: MagicMock, uuid4_mock: MagicMock) -> None:
        task_ids = [
            uuid.UUID("11111111-1111-4111-8111-111111111111"),
            uuid.UUID("22222222-2222-4222-8222-222222222222"),
        ]
        uuid4_mock.side_effect = task_ids
        signatures = [MagicMock(), MagicMock()]
        managers = [MagicMock(), MagicMock()]
        statuses = [QueryStatus(id="query-1", team_id=1), QueryStatus(id="query-2", team_id=1)]
        queued_tasks = list(zip(signatures, managers, statuses, strict=True))

        def assert_ready_for_dispatch() -> None:
            for task_id, signature, manager, status in zip(task_ids, signatures, managers, statuses, strict=True):
                self.assertEqual(status.task_id, str(task_id))
                self.assertIn("chained", status.labels or [])
                signature.set.assert_called_once_with(task_id=str(task_id))
                manager.store_query_status.assert_called_once_with(status)

        chain_mock.return_value.apply_async.side_effect = assert_ready_for_dispatch
        with patch("posthog.clickhouse.client.async_task_chain.get_task_chain", return_value=queued_tasks):
            execute_task_chain()

        chain_mock.assert_called_once_with(*signatures)
        chain_mock.return_value.apply_async.assert_called_once_with()


class TestExecuteProcessQuery(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="test@posthog.com")
        self.organization = Organization.objects.create(name="test")
        self.team = Team.objects.create(organization=self.organization)
        self.query_id = "test_query_id"
        self.query_json = {}
        self.limit_context = None
        self.refresh_requested = False
        self.manager = QueryStatusManager(self.query_id, self.team.id)

    @patch("posthog.clickhouse.client.execute_async.redis.get_client")
    @patch("posthog.api.services.query.process_query_dict")
    def test_execute_process_query(self, mock_process_query_dict, mock_redis_client):
        mock_redis = MagicMock()
        task_id = uuid.uuid4()
        mock_redis.get.return_value = json.dumps(
            {
                "id": self.query_id,
                "team_id": self.team.id,
                "complete": False,
                "error": False,
                "task_id": str(task_id),
            }
        ).encode()
        mock_redis_client.return_value = mock_redis

        def process_query(**kwargs: Any) -> list[float | str]:
            kwargs["query_status"].labels = ["executed"]
            return [float("inf"), float("-inf"), float("nan"), 1.0, "👍"]

        mock_process_query_dict.side_effect = process_query

        execute_process_query(self.team.id, self.user.id, self.query_id, self.query_json, self.limit_context)

        mock_redis_client.assert_called_once()
        mock_process_query_dict.assert_called_once()
        self.assertEqual(mock_process_query_dict.call_args.kwargs["query_id"], self.query_id)
        self.assertEqual(get_query_tags().celery_task_id, task_id)

        # Assert that Redis set method was called with the correct arguments
        self.assertEqual(mock_redis.set.call_count, 2)  # Once on pickup, once on completion
        args, kwargs = mock_redis.set.call_args
        args_loaded = json.loads(args[1])
        self.assertEqual(args_loaded["results"], [None, None, None, 1.0, "👍"])
        self.assertEqual(args_loaded["labels"], ["executed"])

    @patch("posthog.clickhouse.client.execute_async.redis.get_client")
    @patch("posthog.api.services.query.process_query_dict")
    def test_execute_process_query_stores_the_query_cost(self, mock_process_query_dict, mock_redis_client):
        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps(
            {"id": self.query_id, "team_id": self.team.id, "complete": False, "error": False}
        ).encode()
        mock_redis_client.return_value = mock_redis

        def run_and_meter(**kwargs):
            record_request_query_cost(QueryCost(bytes_read=1234, remaining_bytes=99.9))
            return {"results": []}

        mock_process_query_dict.side_effect = run_and_meter

        execute_process_query(self.team.id, self.user.id, self.query_id, self.query_json, self.limit_context)

        args, _kwargs = mock_redis.set.call_args
        stored = json.loads(args[1])
        assert stored["bytes_read"] == 1234
        assert stored["budget_remaining_bytes"] == 99

    @parameterized.expand(
        [
            ("user_safe_ch_error", ExposedCHQueryError("NOT_AN_AGGREGATE"), False, False),
            ("user_safe_hogql_error", ExposedHogQLError("bad query"), False, False),
            ("server_error", ValueError("something broke"), True, False),
            ("filtered_server_error", ValueError("synthetic-filter-secret"), False, True),
            ("filtered_user_safe_error", ExposedHogQLError("synthetic-filter-secret"), False, True),
        ]
    )
    @patch("posthog.clickhouse.client.execute_async.capture_exception")
    @patch("posthog.clickhouse.client.execute_async.redis.get_client")
    @patch("posthog.api.services.query.process_query_dict")
    def test_execute_process_query_only_captures_non_user_safe_errors(
        self, _name, error, should_capture, filtered, mock_process_query_dict, mock_redis_client, mock_capture_exception
    ):
        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps(
            {"id": self.query_id, "team_id": self.team.id, "complete": False, "error": False}
        ).encode()
        mock_redis_client.return_value = mock_redis
        mock_process_query_dict.side_effect = error

        if filtered:
            self.query_json = {
                "kind": "DataVisualizationNode",
                "source": {
                    "kind": "HogQLQuery",
                    "query": "SELECT count() FROM events WHERE {filters}",
                    "filters": {"properties": [{"key": "api_token", "value": ["synthetic-filter-secret"]}]},
                },
            }
        with capture_logs(processors=[add_otel_exception_attributes]) as logs:
            execute_process_query(self.team.id, self.user.id, self.query_id, self.query_json, self.limit_context)

        self.assertEqual(mock_capture_exception.called, should_capture)
        self.assertNotIn("synthetic-filter-secret", json.dumps(logs))
        if filtered:
            failure = next(log for log in logs if log["event"] == "Error processing query async")
            self.assertEqual(failure["error_type"], type(error).__name__)
            self.assertEqual(failure["query_id"], self.query_id)

    @parameterized.expand(
        [
            ("live", {}, True, True),
            ("disabled", {"enabled": False}, True, False),
            ("expired", {"expires_at": datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)}, True, False),
            ("org_disallows_public_sharing", {}, False, False),
        ]
    )
    @patch("posthog.clickhouse.client.execute_async.redis.get_client")
    @patch("posthog.api.services.query.process_query_dict")
    def test_shared_link_run_rebuilds_the_viewer_while_the_share_is_live(
        self, _name, overrides, org_allows_sharing, expect_viewer, mock_process_query_dict, mock_redis_client
    ):
        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps(
            {"id": self.query_id, "team_id": self.team.id, "complete": False, "error": False}
        ).encode()
        mock_redis_client.return_value = mock_redis
        mock_process_query_dict.return_value = []
        sharing_configuration = SharingConfiguration.objects.create(team=self.team, **{"enabled": True, **overrides})
        if not org_allows_sharing:
            self.organization.available_product_features = [
                {"key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS, "name": "Organization security settings"}
            ]
            self.organization.allow_publicly_shared_resources = False
            self.organization.save()

        execute_process_query(
            self.team.id,
            None,
            self.query_id,
            self.query_json,
            self.limit_context,
            sharing_configuration_id=sharing_configuration.id,
        )

        if expect_viewer:
            user = mock_process_query_dict.call_args.kwargs["user"]
            assert isinstance(user, SharedLinkUser)
            assert user.sharing_configuration.id == sharing_configuration.id
        else:
            # A revoked share's run doesn't execute as anyone else; it ends as an error instead.
            mock_process_query_dict.assert_not_called()
            stored = json.loads(mock_redis.set.call_args.args[1])
            assert stored["complete"] is True
            assert stored["error"] is True
            assert stored["results"] is None

    @parameterized.expand(
        [
            ("a real user", True, True),
            # A shared link is read from outside the project, and the scan reports how much data
            # the project holds, so neither it nor the key that addresses it may be stored.
            ("a shared link viewer", False, False),
        ]
    )
    @patch("posthog.clickhouse.client.execute_async.redis.get_client")
    @patch("posthog.api.services.query.process_query_dict")
    def test_a_killed_run_stores_its_scan_only_for_a_real_user(
        self, _name, real_user, expect_scan, mock_process_query_dict, mock_redis_client
    ):
        mock_redis = MagicMock()
        mock_redis.get.return_value = json.dumps(
            {"id": self.query_id, "team_id": self.team.id, "complete": False, "error": False}
        ).encode()
        mock_redis_client.return_value = mock_redis
        error = ExposedCHQueryError("query timed out")
        error.cache_key = "cache_key_1"
        error.query_scan = {"rows_read": 41_200, "duration_ms": 19_000, "killed": True, "analysis_requested": True}
        mock_process_query_dict.side_effect = error
        sharing_configuration = None if real_user else SharingConfiguration.objects.create(team=self.team, enabled=True)

        execute_process_query(
            self.team.id,
            self.user.id if real_user else None,
            self.query_id,
            self.query_json,
            self.limit_context,
            sharing_configuration_id=sharing_configuration.id if sharing_configuration else None,
        )

        stored = json.loads(mock_redis.set.call_args.args[1])
        assert (stored.get("cache_key") == "cache_key_1") is expect_scan
        assert (stored.get("query_scan") is not None) is expect_scan


class ClickhouseClientTestCase(TestCase, ClickhouseTestMixin):
    def setUp(self):
        self.user = User.objects.create(email="test@posthog.com", id=1337)
        self.organization: Organization = Organization.objects.create(name="test")
        self.team: Team = Team.objects.create(organization=self.organization)
        self.team_id: int = self.team.pk
        self.user_id: int = self.user.id

    @snapshot_clickhouse_queries
    def test_async_query_client(self):
        query = build_query("SELECT 1+1")
        query_id = client.enqueue_process_query_task(self.team, self.user.id, query, _test_only_bypass_celery=True).id
        result = client.get_query_status(self.team.id, query_id)
        self.assertFalse(result.error, result.error_message or "<no error message>")
        self.assertTrue(result.complete)
        self.assertIsNotNone(result.start_time)
        self.assertIsNotNone(result.pickup_time)
        self.assertIsNotNone(result.end_time)
        assert result.results is not None
        self.assertEqual(result.results["results"], [[2]])

    def test_enqueued_query_tags_carry_the_traceparent(self):
        from posthog.clickhouse.query_tagging import tags_context

        with (
            patch("posthog.tasks.tasks.process_query_task.si") as signature,
            patch("posthog.clickhouse.client.execute_async.add_task_to_on_commit"),
            tags_context(
                client_query_id="dashboard-v2-batch-1",
                traceparent="00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
            ),
        ):
            client.enqueue_process_query_task(self.team, self.user.id, build_query("SELECT 1"))

        sent_tags = signature.call_args.args[4]
        self.assertEqual(sent_tags["client_query_id"], "dashboard-v2-batch-1")
        self.assertEqual(sent_tags["traceparent"], "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01")

    def test_async_query_posthog_ai_limit(self):
        query = build_query("SELECT arrayJoin(range(1, 100001))")
        query_id = client.enqueue_process_query_task(
            self.team, self.user.id, query, _test_only_bypass_celery=True, is_posthog_ai=True
        ).id
        result = client.get_query_status(self.team.id, query_id)
        self.assertFalse(result.error, result.error_message or "<no error message>")
        self.assertTrue(result.complete)
        assert result.results is not None
        self.assertEqual(len(result.results["results"]), DEFAULT_POSTHOG_AI_RETURNED_ROWS)

    def test_async_query_posthog_ai_limit_with_explicit_limit(self):
        query = build_query("SELECT arrayJoin(range(1, 100001)) LIMIT 300")
        query_id = client.enqueue_process_query_task(
            self.team, self.user.id, query, _test_only_bypass_celery=True, is_posthog_ai=True
        ).id
        result = client.get_query_status(self.team.id, query_id)
        self.assertFalse(result.error, result.error_message or "<no error message>")
        self.assertTrue(result.complete)
        assert result.results is not None
        self.assertEqual(len(result.results["results"]), 300)

    def test_async_query_client_errors(self):
        query = build_query("SELECT WOW SUCH DATA FROM NOWHERE THIS WILL CERTAINLY WORK")
        query_id = uuid.uuid4().hex
        try:
            client.enqueue_process_query_task(
                self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
            )
        except Exception:
            pass

        result = client.get_query_status(self.team.id, query_id)
        self.assertTrue(result.error)
        self.assertTrue(result.complete)
        self.assertIsNotNone(result.start_time)
        self.assertIsNotNone(result.pickup_time)
        self.assertIsNotNone(result.end_time)
        assert result.error_message
        self.assertRegex(result.error_message, "trailing tokens after expression")
        self.assertEqual(result.error_code, "hogql_syntax_error")

    def test_async_query_user_safe_error_carries_error_code(self):
        query = build_query("SELECT * FROM events")
        query_id = uuid.uuid4().hex

        with patch("posthog.api.services.query.process_query_dict", side_effect=ClickHouseQueryMemoryLimitExceeded()):
            client.enqueue_process_query_task(
                self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
            )

        result = client.get_query_status(self.team.id, query_id)
        self.assertTrue(result.error)
        self.assertTrue(result.complete)
        assert result.error_message
        self.assertEqual(result.error_code, ClickHouseQueryMemoryLimitExceeded.default_code)

    @parameterized.expand(
        [
            # code_name can be lost when an internal error is re-raised from another thread.
            ("without_user_copy", InternalCHQueryError("DB::Exception: stored-secret", code=62), "syntax_error"),
            (
                "temporary_server_fault",
                InternalCHQueryError("DB::Exception: stored-secret", code=252),
                "too_many_parts",
            ),
            (
                "unknown_server_fault",
                InternalCHQueryError("DB::Exception: stored-secret", code=999_999),
                "clickhouse_999999",
            ),
            (
                "python_error",
                json.JSONDecodeError("stored-secret", "stored-secret", 0),
                "unhandled_json_decode_error",
            ),
        ]
    )
    def test_async_query_internal_error_code(self, _name, error, expected_code):
        query = build_query("SELECT * FROM events")
        query_id = uuid.uuid4().hex

        with (
            patch("posthog.api.services.query.process_query_dict", side_effect=error),
            patch("posthog.clickhouse.client.execute_async.capture_exception") as mock_capture,
        ):
            client.enqueue_process_query_task(
                self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
            )

        result = client.get_query_status(self.team.id, query_id)
        self.assertTrue(result.error)
        self.assertIsNone(result.error_message)
        self.assertEqual(result.error_code, expected_code)
        mock_capture.assert_called_once_with(error)

    @parameterized.expand(
        [
            (
                "staff_internal_rejection",
                True,
                InternalCHQueryError("Unknown column", code=47),
                "unknown_identifier",
                None,
                True,
            ),
            (
                "exposed_rejection",
                False,
                ExposedCHQueryError("Expected an integer argument", code=43),
                "illegal_type_of_argument",
                "Expected an integer argument",
                False,
            ),
            (
                "changed_storage_file",
                False,
                CHQueryErrorS3FileChangedDuringRead("A file changed. Retry the query.", code=117),
                "s3_file_changed_during_read",
                "A file changed. Retry the query.",
                False,
            ),
            (
                "staff_exposed_rejection",
                True,
                ExposedCHQueryError("Expected an integer argument", code=43),
                "illegal_type_of_argument",
                "Expected an integer argument",
                False,
            ),
            (
                "wrapped_database_error",
                False,
                _exposed_from(ConnectionError("stored-secret"), "Warehouse connection failed"),
                "unhandled_connection_error",
                "Warehouse connection failed",
                False,
            ),
            (
                "wrapped_query_error",
                False,
                _exposed_from(QueryError("Unknown table `evnts`."), "Warehouse SQL is invalid"),
                "hogql_query_error",
                "Warehouse SQL is invalid",
                False,
            ),
        ]
    )
    def test_async_query_rejection_code_is_independent_of_message_exposure(
        self, _name, is_staff, error, expected_code, expected_message, captured
    ):
        self.user.is_staff = is_staff
        self.user.save(update_fields=["is_staff"])
        query_id = uuid.uuid4().hex
        with (
            patch("posthog.api.services.query.process_query_dict", side_effect=error),
            patch("posthog.clickhouse.client.execute_async.capture_exception") as mock_capture,
        ):
            client.enqueue_process_query_task(
                self.team, self.user.id, build_query("SELECT 1"), query_id=query_id, _test_only_bypass_celery=True
            )
        result = client.get_query_status(self.team.id, query_id)
        self.assertTrue(result.error)
        self.assertEqual(result.error_code, expected_code)
        self.assertEqual(result.error_message, expected_message)
        self.assertEqual(mock_capture.called, captured)

    def test_async_query_server_errors(self):
        query = build_query("SELECT * FROM events")

        with patch("posthog.api.services.query.process_query_dict", side_effect=ClickHouseAtCapacity()):
            self.assertRaises(
                ClickHouseAtCapacity,
                client.enqueue_process_query_task,
                **{"team": self.team, "user_id": self.user.id, "query_json": query, "_test_only_bypass_celery": True},
            )

            query_id = uuid.uuid4().hex
            try:
                client.enqueue_process_query_task(
                    self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
                )
            except Exception:
                pass

        # Transient capacity errors leave the status re-runnable (not complete, not errored)
        # so the Celery retry doesn't short-circuit on the `if query_status.complete` guard.
        result = client.get_query_status(self.team.id, query_id)
        self.assertFalse(result.error)
        self.assertFalse(result.complete)
        assert result.error_message is None
        self.assertIsNotNone(result.start_time)
        self.assertIsNotNone(result.pickup_time)
        self.assertIsNotNone(result.end_time)

    def test_async_query_client_uuid(self):
        query = build_query("SELECT toUUID('00000000-0000-0000-0000-000000000000')")
        query_id = client.enqueue_process_query_task(self.team, self.user.id, query, _test_only_bypass_celery=True).id
        result = client.get_query_status(self.team.id, query_id)
        self.assertFalse(result.error, result.error_message or "<no error message>")
        self.assertTrue(result.complete)
        assert result.results is not None
        self.assertEqual(result.results["results"], [["00000000-0000-0000-0000-000000000000"]])

    def test_async_query_client_does_not_leak(self):
        query = build_query("SELECT 1+1")
        wrong_team = 5
        query_id = client.enqueue_process_query_task(self.team, self.user.id, query, _test_only_bypass_celery=True).id

        try:
            client.get_query_status(wrong_team, query_id)
        except Exception as e:
            self.assertEqual(str(e), f"Query {query_id} not found for team {wrong_team}")

    @parameterized.expand(
        [
            ("still_running", None, 1),
            ("finished", False, 2),
            ("failed", True, 2),
        ]
    )
    @patch("posthog.clickhouse.client.execute_process_query")
    def test_async_query_client_joins_only_a_run_still_going(
        self, _name, finished_with_error, expected_runs, execute_process_query_mock
    ):
        query = build_query("SELECT 4 + 4")
        query_id = uuid.uuid4().hex
        manager = QueryStatusManager(query_id, self.team.id)
        client.enqueue_process_query_task(
            self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
        )
        if finished_with_error is not None:
            status = manager.get_query_status()
            status.complete = True
            status.error = finished_with_error
            manager.store_query_status(status)

        # The same query ID twice more: joined while the run is going, rerun once it has finished.
        client.enqueue_process_query_task(
            self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
        )
        client.enqueue_process_query_task(
            self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
        )

        self.assertEqual(execute_process_query_mock.call_count, expected_runs)

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_async_query_client_is_lazy_but_not_too_lazy(self, execute_process_query_mock):
        query = build_query("SELECT 8 + 8")
        query_id = uuid.uuid4().hex
        client.enqueue_process_query_task(
            self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
        )

        # Try the same query again, but with force
        client.enqueue_process_query_task(
            self.team, self.user, query, query_id=query_id, _test_only_bypass_celery=True, force=True
        )

        # Try the same query again (for good measure!)
        client.enqueue_process_query_task(
            self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
        )

        # Assert that we called clickhouse twice
        self.assertEqual(execute_process_query_mock.call_count, 2)

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_async_query_client_manual_query_uuid(self, execute_process_query_mock):
        # This is a unique test because technically in the test pattern `SELECT 8 + 8` is already
        # in redis. This tests to make sure it is treated as a unique run of that query
        query = build_query("SELECT 8 + 8")
        query_id = "I'm so unique"
        client.enqueue_process_query_task(
            self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
        )

        # Try the same query again, but with force
        client.enqueue_process_query_task(
            self.team, self.user, query, query_id=query_id, _test_only_bypass_celery=True, force=True
        )

        # Try the same query again (for good measure!)
        client.enqueue_process_query_task(
            self.team, self.user.id, query, query_id=query_id, _test_only_bypass_celery=True
        )

        # Assert that we called clickhouse twice
        self.assertEqual(execute_process_query_mock.call_count, 2)

    @patch("posthog.clickhouse.client.execute_process_query")
    @patch("posthog.api.services.query.process_query_dict")
    def test_async_query_refreshes_if_requested(self, process_query_dict_mock, execute_process_query_mock):
        query = build_query("SELECT 8 + 8")
        query_id = "query_id"

        client.enqueue_process_query_task(
            self.team,
            self.user.id,
            query,
            query_id=query_id,
            _test_only_bypass_celery=True,
            refresh_requested=True,
        )

        self.assertEqual(process_query_dict_mock.call_count, 0)
        self.assertEqual(execute_process_query_mock.call_count, 1)

    @patch("posthog.clickhouse.client.async_task_chain.execute_task_chain")
    @patch("django.db.transaction.on_commit")
    def test_context_manager_exit(self, on_commit_mock, execute_task_chain_mock):
        mock_chain: list[Any] = []
        with patch("posthog.clickhouse.client.async_task_chain.get_task_chain", return_value=mock_chain):
            with transaction.atomic():
                with task_chain_context():
                    query1 = build_query("SELECT 8 + 8")
                    query_id1 = "I'm so unique"
                    client.enqueue_process_query_task(self.team, self.user.id, query1, query_id=query_id1)

                    query2 = build_query("SELECT 4 + 4")
                    query_id2 = "I'm so unique 2"
                    client.enqueue_process_query_task(self.team, self.user.id, query2, query_id=query_id2)

                on_commit_mock.assert_called_once()
                on_commit_callback = on_commit_mock.call_args[0][0]
                on_commit_callback()

        execute_task_chain_mock.assert_called_once()

        self.assertEqual(len(mock_chain), 2)

    def test_client_strips_comments_from_request(self):
        """
        To ensure we can easily copy queries from `system.query_log` in e.g.
        Metabase, we strip comments from the query we send. Metabase doesn't
        display multilined output.

        See https://github.com/metabase/metabase/issues/14253

        Note I'm not really testing much complexity, I trust that those will
        come out as failures in other tests.
        """

        # First add in the request information that should be added to the sql.
        # We check this to make sure it is not removed by the comment stripping
        with self.capture_select_queries() as sqls:
            tag_queries(kind="request", id="1", user_id=self.user_id)
            sync_execute(
                query="""
                    -- this request returns 1
                    SELECT 1
                """
            )
            self.assertEqual(len(sqls), 1)
            first_query = sqls[0]
            self.assertIn(f"SELECT 1", first_query)
            self.assertNotIn("this request returns", first_query)

            # Make sure it still includes the "annotation" comment that includes
            # request routing information for debugging purposes
            self.assertIn(f"/* user_id:{self.user_id} request:1 */", first_query)

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_query_deduplication_prevents_duplicate_execution(self, execute_process_query_mock):
        """Test that identical queries with same cache_key are deduplicated and only one execution occurs."""
        query = build_query("SELECT count() FROM events WHERE event = 'test_event'")
        cache_key = "test_cache_key_12345"

        # Execute same query multiple times with same cache_key
        query_status1 = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, _test_only_bypass_celery=True
        )
        query_status2 = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, _test_only_bypass_celery=True
        )
        query_status3 = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, _test_only_bypass_celery=True
        )

        # All should return the same query_id (first one)
        self.assertEqual(query_status1.id, query_status2.id, "First and second queries should have same ID")
        self.assertEqual(query_status2.id, query_status3.id, "Second and third queries should have same ID")

        # Only one execution should occur
        execute_process_query_mock.assert_called_once()

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_share_link_does_not_join_another_principals_run(self, execute_process_query_mock):
        query = build_query("SELECT count() FROM events WHERE event = 'test_event'")
        cache_key = "shared_cache_key"
        share_label = "shared-link:1"

        member_run = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, query_id=cache_key, _test_only_bypass_celery=True
        )
        share_run = client.enqueue_process_query_task(
            self.team,
            None,
            query,
            cache_key=cache_key,
            query_id=f"{cache_key}-{share_label}",
            labels=[share_label],
            join_requires_label=share_label,
            _test_only_bypass_celery=True,
        )
        share_rerun = client.enqueue_process_query_task(
            self.team,
            None,
            query,
            cache_key=cache_key,
            query_id=f"{cache_key}-{share_label}",
            labels=[share_label],
            join_requires_label=share_label,
            _test_only_bypass_celery=True,
        )
        member_rerun = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, _test_only_bypass_celery=True
        )

        # The share gets its own run and keeps joining it; the member keeps joining theirs.
        self.assertNotEqual(member_run.id, share_run.id)
        self.assertEqual(share_run.id, share_rerun.id)
        self.assertEqual(member_run.id, member_rerun.id)
        self.assertEqual(execute_process_query_mock.call_count, 2)

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_query_deduplication_different_cache_keys_not_deduplicated(self, execute_process_query_mock):
        """Test that queries with different cache_keys are not deduplicated."""
        query = build_query("SELECT count() FROM events WHERE event = 'test_event'")

        # Execute same query with different cache_keys
        query_status1 = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key="cache_key_1", _test_only_bypass_celery=True
        )
        query_status2 = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key="cache_key_2", _test_only_bypass_celery=True
        )
        query_status3 = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key="cache_key_3", _test_only_bypass_celery=True
        )

        # All should have different query_ids
        self.assertNotEqual(query_status1.id, query_status2.id, "Different cache_keys should have different IDs")
        self.assertNotEqual(query_status2.id, query_status3.id, "Different cache_keys should have different IDs")
        self.assertNotEqual(query_status1.id, query_status3.id, "Different cache_keys should have different IDs")

        # All should execute separately
        self.assertEqual(execute_process_query_mock.call_count, 3)

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_query_deduplication_no_cache_key_not_deduplicated(self, execute_process_query_mock):
        """Test that queries without cache_key are not deduplicated."""
        query = build_query("SELECT count() FROM events WHERE event = 'test_event'")

        # Execute same query multiple times without cache_key
        query_status1 = client.enqueue_process_query_task(self.team, self.user.id, query, _test_only_bypass_celery=True)
        query_status2 = client.enqueue_process_query_task(self.team, self.user.id, query, _test_only_bypass_celery=True)
        query_status3 = client.enqueue_process_query_task(self.team, self.user.id, query, _test_only_bypass_celery=True)

        # All should have different query_ids
        self.assertNotEqual(query_status1.id, query_status2.id, "No cache_key should have different IDs")
        self.assertNotEqual(query_status2.id, query_status3.id, "No cache_key should have different IDs")
        self.assertNotEqual(query_status1.id, query_status3.id, "No cache_key should have different IDs")

        # All should execute separately
        self.assertEqual(execute_process_query_mock.call_count, 3)

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_query_deduplication_force_bypasses_deduplication(self, execute_process_query_mock):
        """Test that force=True bypasses deduplication."""
        query = build_query("SELECT count() FROM events WHERE event = 'test_event'")
        cache_key = "test_cache_key_force"
        query_id = "force_test_query_id"

        # Execute query normally first
        query_status1 = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, query_id=query_id, _test_only_bypass_celery=True
        )

        # Execute same query with force=True (should re-execute with same query_id)
        query_status2 = client.enqueue_process_query_task(
            self.team,
            self.user.id,
            query,
            cache_key=cache_key,
            query_id=query_id,
            force=True,
            _test_only_bypass_celery=True,
        )

        # Should have same query_id (force reuses query_id but forces execution)
        self.assertEqual(query_status1.id, query_status2.id, "Force should reuse query_id")

        # Both should execute (force bypasses deduplication)
        self.assertEqual(execute_process_query_mock.call_count, 2)

    @parameterized.expand(
        [
            ("failed_task", True),
            ("succeeded_task", False),
        ]
    )
    @patch("posthog.clickhouse.client.execute_process_query")
    def test_stale_mapping_from_completed_task_does_not_block_reenqueue(
        self, _name, task_errored, execute_process_query_mock
    ):
        query = build_query("SELECT 1")
        cache_key = "stale_mapping_cache_key"
        old_query_id = "old_completed_query_id"

        # Simulate a stale mapping: previous task completed but did not clean up
        old_manager = QueryStatusManager(old_query_id, self.team.id)
        old_manager.store_query_status(
            QueryStatus(id=old_query_id, team_id=self.team.id, complete=True, error=task_errored)
        )
        old_manager.register_cache_key_mapping(cache_key)

        new_status = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, _test_only_bypass_celery=True
        )

        # A new task was enqueued — not the old completed one returned
        execute_process_query_mock.assert_called_once()
        assert new_status.id != old_query_id
        assert not new_status.complete
        # The new task registered its own mapping, replacing the stale one
        assert old_manager.get_running_query_by_cache_key(cache_key) == new_status.id

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_in_progress_mapping_still_deduplicates(self, execute_process_query_mock):
        query = build_query("SELECT 1")
        cache_key = "in_progress_cache_key"
        in_progress_query_id = "in_progress_query_id"

        in_progress_manager = QueryStatusManager(in_progress_query_id, self.team.id)
        in_progress_manager.store_query_status(
            QueryStatus(id=in_progress_query_id, team_id=self.team.id, complete=False, error=False)
        )
        in_progress_manager.register_cache_key_mapping(cache_key)

        second_status = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, _test_only_bypass_celery=True
        )

        # No new task should be enqueued
        execute_process_query_mock.assert_not_called()
        assert second_status.id == in_progress_query_id

    @patch("posthog.clickhouse.client.execute_process_query")
    def test_expired_query_status_with_stale_mapping_cleans_up_and_reenqueues(self, execute_process_query_mock):
        query = build_query("SELECT 1")
        cache_key = "expired_status_cache_key"
        expired_query_id = "expired_query_id"

        # Register a mapping for a query whose status has already expired in Redis (no store_query_status call)
        expired_manager = QueryStatusManager(expired_query_id, self.team.id)
        expired_manager.register_cache_key_mapping(cache_key)

        new_status = client.enqueue_process_query_task(
            self.team, self.user.id, query, cache_key=cache_key, _test_only_bypass_celery=True
        )

        # A new task was enqueued
        execute_process_query_mock.assert_called_once()
        assert new_status.id != expired_query_id
        assert not new_status.complete
        # Stale mapping was replaced with the new query's mapping
        assert expired_manager.get_running_query_by_cache_key(cache_key) == new_status.id
