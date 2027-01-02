from datetime import timedelta

import pytest
import time_machine
from unittest.mock import MagicMock, patch

from django.db import OperationalError
from django.utils import timezone

from asgiref.sync import async_to_sync
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from products.tasks.backend.constants import STOPPED_BEFORE_TURN_CLOSED_STATE_KEY
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.temporal.metrics import record_run_token_usage
from products.tasks.backend.temporal.process_task.activities.update_task_run_status import (
    SANDBOX_GONE_STATE_KEY,
    TIMED_OUT_INACTIVITY_STATE_KEY,
    TIMED_OUT_WALL_CLOCK_STATE_KEY,
    USAGE_METRICS_RECORDED_STATE_KEY,
    UpdateTaskRunStatusInput,
    update_task_run_status,
)

TOKEN_USAGE = {"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500, "turns": 3}


class _RecordingMetric:
    def __init__(self, sink, name, attributes):
        self.sink = sink
        self.name = name
        self.attributes = attributes

    def record(self, value):
        self.sink.append((self.name, value, self.attributes))

    def add(self, value):
        self.sink.append((self.name, value, self.attributes))


class _RecordingMetricMeter:
    def __init__(self, sink, attributes=None):
        self.sink = sink
        self.attributes = dict(attributes or {})

    def with_additional_attributes(self, additional_attributes):
        return _RecordingMetricMeter(self.sink, {**self.attributes, **dict(additional_attributes)})

    def create_counter(self, name, description=None, unit=None):
        return _RecordingMetric(self.sink, name, self.attributes)

    def create_histogram(self, name, description=None, unit=None):
        return _RecordingMetric(self.sink, name, self.attributes)


async def _run_update_task_run_status(
    activity_environment: ActivityEnvironment, input_data: UpdateTaskRunStatusInput
) -> None:
    await activity_environment.run(update_task_run_status, input_data)


@pytest.mark.requires_secrets
class TestUpdateTaskRunStatusActivity:
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "status,environment,sets_completed_at",
        [
            (TaskRun.Status.IN_PROGRESS, TaskRun.Environment.CLOUD, False),
            (TaskRun.Status.COMPLETED, TaskRun.Environment.CLOUD, True),
            (TaskRun.Status.FAILED, TaskRun.Environment.CLOUD, True),
            (TaskRun.Status.CANCELLED, TaskRun.Environment.CLOUD, True),
            (TaskRun.Status.CANCELLED, TaskRun.Environment.LOCAL, False),
        ],
    )
    def test_updates_status(self, activity_environment, test_task_run, status, environment, sets_completed_at):
        test_task_run.environment = environment
        test_task_run.save(update_fields=["environment"])
        input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=status)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        test_task_run.refresh_from_db()
        assert test_task_run.status == status
        if sets_completed_at:
            assert test_task_run.completed_at is not None
        else:
            assert test_task_run.completed_at is None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "status,agent_status_after",
        [
            pytest.param(TaskRun.Status.IN_PROGRESS, None, id="a_starting_run_has_no_agent_yet"),
            pytest.param(TaskRun.Status.COMPLETED, TaskRun.AgentStatus.READY, id="a_finished_run_keeps_it"),
        ],
    )
    def test_only_a_start_clears_the_agent_status(
        self, activity_environment, test_task_run, status, agent_status_after
    ):
        TaskRun.objects.filter(id=test_task_run.id).update(agent_status=TaskRun.AgentStatus.READY)

        input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=status)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        test_task_run.refresh_from_db()
        assert test_task_run.agent_status == agent_status_after

    @pytest.mark.django_db(transaction=True)
    def test_cancelled_run_is_not_resurrected_by_a_late_workflow_completion(self, activity_environment, test_task_run):
        # A run cancelled out of band (for example on owner deactivation) must stay
        # cancelled even if its own workflow finishes and reports completed afterward.
        test_task_run.status = TaskRun.Status.CANCELLED
        test_task_run.save(update_fields=["status"])

        input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=TaskRun.Status.COMPLETED)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        test_task_run.refresh_from_db()
        assert test_task_run.status == TaskRun.Status.CANCELLED

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("status", [TaskRun.Status.COMPLETED, TaskRun.Status.FAILED, TaskRun.Status.CANCELLED])
    def test_terminal_run_refuses_to_start(self, activity_environment, test_task_run, status):
        test_task_run.status = status
        test_task_run.save(update_fields=["status"])

        input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=TaskRun.Status.IN_PROGRESS)
        with pytest.raises(ApplicationError) as exc_info:
            async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        assert exc_info.value.non_retryable is True
        test_task_run.refresh_from_db()
        assert test_task_run.status == status

    @pytest.mark.django_db(transaction=True)
    def test_updates_error_message(self, activity_environment, test_task_run):
        error_msg = "Something went wrong"
        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=TaskRun.Status.FAILED,
            error_message=error_msg,
            error_type="RepositoryAccessError",
        )
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        test_task_run.refresh_from_db()
        assert test_task_run.error_message == error_msg
        assert test_task_run.state["failure_error_type"] == "RepositoryAccessError"

    @pytest.mark.django_db(transaction=True)
    def test_timed_out_inactivity_sets_state_marker_without_error_message(self, activity_environment, test_task_run):
        test_task_run.state = {**(test_task_run.state or {}), "existing_key": "kept"}
        test_task_run.save(update_fields=["state"])

        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=TaskRun.Status.COMPLETED,
            timed_out_inactivity=True,
        )
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        test_task_run.refresh_from_db()
        assert test_task_run.status == TaskRun.Status.COMPLETED
        assert test_task_run.error_message is None
        assert test_task_run.state.get("timed_out_inactivity") is True
        # Merge, not replace: pre-existing state keys survive the marker write.
        assert test_task_run.state.get("existing_key") == "kept"

    @pytest.mark.django_db(transaction=True)
    def test_timed_out_unclaimed_prewarm_soft_deletes_task(
        self, activity_environment: ActivityEnvironment, test_task_run: TaskRun
    ) -> None:
        test_task_run.task.title = ""
        test_task_run.task.description = ""
        test_task_run.task.save(update_fields=["title", "description", "updated_at"])
        test_task_run.state = {"prewarmed": True, "await_user_message": True}
        test_task_run.save(update_fields=["state", "updated_at"])

        async_to_sync(_run_update_task_run_status)(
            activity_environment,
            UpdateTaskRunStatusInput(
                run_id=str(test_task_run.id),
                status=TaskRun.Status.COMPLETED,
                timed_out_inactivity=True,
            ),
        )

        test_task_run.task.refresh_from_db()
        assert test_task_run.task.deleted is True

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "state,timed_out,expected_reason",
        [
            ({"prewarmed": True, "await_user_message": True}, True, "idle_timeout"),
            ({"prewarmed": True, "await_user_message": True}, False, "other"),
            # Activation clears `await_user_message`, so this warm was used. Counting it as a miss
            # would understate the warm hit rate the rollout decision reads.
            ({"prewarmed": True}, True, None),
            # Mid-activation: the marker is set before the first message is signaled and
            # `await_user_message` is cleared only after, so a run that terminalizes in between still
            # carries both older markers while already counted as activated.
            ({"prewarmed": True, "await_user_message": True, "warm_activated": True}, True, None),
            # Never warmed at all — a plain run terminalizing is not a warm miss.
            ({}, True, None),
        ],
    )
    def test_counts_a_warm_run_that_terminalized_unused(
        self, activity_environment: ActivityEnvironment, test_task_run: TaskRun, state, timed_out, expected_reason
    ) -> None:
        test_task_run.state = state
        test_task_run.save(update_fields=["state", "updated_at"])

        with patch("products.tasks.backend.metrics.observe_prewarmed_unused") as m_observe:
            async_to_sync(_run_update_task_run_status)(
                activity_environment,
                UpdateTaskRunStatusInput(
                    run_id=str(test_task_run.id),
                    status=TaskRun.Status.COMPLETED,
                    timed_out_inactivity=timed_out,
                ),
            )

        if expected_reason is None:
            m_observe.assert_not_called()
        else:
            assert m_observe.call_args.kwargs["reason"] == expected_reason

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "marker,status",
        [
            (TIMED_OUT_WALL_CLOCK_STATE_KEY, TaskRun.Status.FAILED),
            (SANDBOX_GONE_STATE_KEY, TaskRun.Status.FAILED),
            (TIMED_OUT_WALL_CLOCK_STATE_KEY, TaskRun.Status.COMPLETED),
        ],
    )
    def test_timeout_marker_is_recorded_in_state(self, activity_environment, test_task_run, marker, status):
        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=status,
            timeout_marker=marker,
        )
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        test_task_run.refresh_from_db()
        assert test_task_run.status == status
        assert test_task_run.error_message is None
        assert test_task_run.state.get(marker) is True

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "timed_out_inactivity,timeout_marker,end_of_turn_received,flagged",
        [
            (True, None, False, True),
            (True, None, None, True),
            (True, None, True, False),
            (False, SANDBOX_GONE_STATE_KEY, False, True),
            (False, SANDBOX_GONE_STATE_KEY, True, False),
            (False, TIMED_OUT_WALL_CLOCK_STATE_KEY, False, False),
            (False, None, False, False),
        ],
    )
    def test_a_run_stopped_before_its_turn_closed_is_flagged(
        self, activity_environment, test_task_run, timed_out_inactivity, timeout_marker, end_of_turn_received, flagged
    ):
        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=TaskRun.Status.COMPLETED,
            timed_out_inactivity=timed_out_inactivity,
            timeout_marker=timeout_marker,
            end_of_turn_received=end_of_turn_received,
        )
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        test_task_run.refresh_from_db()
        assert ((test_task_run.state or {}).get(STOPPED_BEFORE_TURN_CLOSED_STATE_KEY) is True) == flagged

    @pytest.mark.django_db(transaction=True)
    def test_unknown_timeout_marker_is_not_written(self, activity_environment, test_task_run):
        # The marker comes off the wire, so only allowlisted keys may reach TaskRun.state.
        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=TaskRun.Status.FAILED,
            timeout_marker="arbitrary_key",
        )
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        test_task_run.refresh_from_db()
        assert "arbitrary_key" not in (test_task_run.state or {})

    @pytest.mark.django_db(transaction=True)
    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_publishes_stream_state_event(self, mock_publish_stream_state_event, activity_environment, test_task_run):
        input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=TaskRun.Status.IN_PROGRESS)

        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        mock_publish_stream_state_event.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "status,expected_event,agent_version_expected,agent_version_matches_pin",
        [
            (TaskRun.Status.COMPLETED, "task_run_completed", "2.4.213", True),
            (TaskRun.Status.FAILED, "task_run_failed", "2.4.233", False),
        ],
    )
    @patch("products.tasks.backend.temporal.process_task.activities.update_task_run_status.record_run_token_usage")
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    def test_terminal_transition_captures_analytics_with_usage(
        self,
        mock_capture,
        mock_record,
        activity_environment,
        test_task_run,
        status,
        expected_event,
        agent_version_expected,
        agent_version_matches_pin,
    ):
        test_task_run.state = {
            **(test_task_run.state or {}),
            "token_usage": dict(TOKEN_USAGE),
            "rtk_effective": True,
            "benjamin_effective": True,
            "benjamin_version": "2026.08.1",
            "agent_version": "2.4.213",
            "agent_version_expected": agent_version_expected,
            "model": "gpt-5.6-sol",
            "runtime_adapter": "codex",
            "budget_guard": {
                "cap_usd": 20,
                "spent_usd": 14.5,
                "stage": "warn",
                "mode": "publish",
                "steers": [{"stage": "warn", "spent_usd": 14.1, "delivered": True}],
            },
        }
        test_task_run.save(update_fields=["state"])

        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=status,
            error_message="boom" if status == TaskRun.Status.FAILED else None,
        )
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        captured = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == expected_event]
        assert len(captured) == 1
        props = captured[0].kwargs["properties"]
        assert props["input_tokens"] == 1200
        assert props["total_tokens"] == 1500
        assert props["usage_turns"] == 3
        assert props["rtk_enabled"] is True
        assert props["benjamin_enabled"] is True
        assert props["benjamin_version"] == "2026.08.1"
        assert props["agent_version"] == "2.4.213"
        assert props["agent_version_expected"] == agent_version_expected
        assert props["agent_version_matches_pin"] is agent_version_matches_pin
        assert props["run_environment"] == test_task_run.environment
        assert props["termination_reason"] is None
        assert props["budget_cap_usd"] == 20
        assert props["budget_spent_usd"] == 14.5
        assert props["budget_stage"] == "warn"
        assert props["budget_steers"] == 1
        assert props["budget_steers_delivered"] == 1
        mock_record.assert_called_once()
        assert mock_record.call_args.kwargs["rtk_enabled"] is True
        assert mock_record.call_args.kwargs["benjamin_enabled"] is True
        assert mock_record.call_args.kwargs["model"] == "gpt-5.6-sol"
        assert mock_record.call_args.kwargs["runtime_adapter"] == "codex"
        assert mock_record.call_args.kwargs["status"] == status
        test_task_run.refresh_from_db()
        assert test_task_run.state[USAGE_METRICS_RECORDED_STATE_KEY] is True

    @pytest.mark.django_db(transaction=True)
    @patch("products.tasks.backend.temporal.process_task.activities.update_task_run_status.record_run_token_usage")
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    def test_agent_terminalized_run_still_records_usage_metrics_once(
        self, mock_capture, mock_record, activity_environment, test_task_run
    ):
        test_task_run.status = TaskRun.Status.COMPLETED
        test_task_run.state = {**(test_task_run.state or {}), "token_usage": dict(TOKEN_USAGE)}
        test_task_run.save(update_fields=["status", "state"])

        input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=TaskRun.Status.COMPLETED)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        mock_record.assert_called_once()
        assert mock_record.call_args.kwargs["status"] == TaskRun.Status.COMPLETED
        test_task_run.refresh_from_db()
        assert test_task_run.state[USAGE_METRICS_RECORDED_STATE_KEY] is True
        assert [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "task_run_completed"] == []

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "status,timed_out_inactivity,timeout_marker,error_message,expected_event,expected_reason,run_output,expected_pr_created",
        [
            (
                TaskRun.Status.COMPLETED,
                True,
                None,
                None,
                "task_run_completed",
                TIMED_OUT_INACTIVITY_STATE_KEY,
                None,
                False,
            ),
            (
                TaskRun.Status.FAILED,
                False,
                TIMED_OUT_WALL_CLOCK_STATE_KEY,
                None,
                "task_run_failed",
                TIMED_OUT_WALL_CLOCK_STATE_KEY,
                None,
                None,
            ),
            (
                TaskRun.Status.COMPLETED,
                False,
                TIMED_OUT_WALL_CLOCK_STATE_KEY,
                None,
                "task_run_completed",
                TIMED_OUT_WALL_CLOCK_STATE_KEY,
                None,
                False,
            ),
            (
                TaskRun.Status.COMPLETED,
                False,
                SANDBOX_GONE_STATE_KEY,
                "Sandbox stopped: killed with exit code 137, usually because it ran out of memory. Resume to continue.",
                "task_run_completed",
                SANDBOX_GONE_STATE_KEY,
                None,
                False,
            ),
            (
                TaskRun.Status.COMPLETED,
                False,
                None,
                None,
                "task_run_completed",
                None,
                {"pr_url": "https://github.com/PostHog/posthog/pull/42"},
                True,
            ),
            (
                TaskRun.Status.COMPLETED,
                False,
                None,
                None,
                "task_run_completed",
                None,
                "https://github.com/PostHog/posthog/pull/42",
                False,
            ),
            (
                TaskRun.Status.COMPLETED,
                False,
                None,
                None,
                "task_run_completed",
                None,
                ["https://github.com/PostHog/posthog/pull/42"],
                False,
            ),
        ],
    )
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    def test_terminal_analytics_carries_termination_reason(
        self,
        mock_capture,
        activity_environment,
        test_task_run,
        status,
        timed_out_inactivity,
        timeout_marker,
        error_message,
        expected_event,
        expected_reason,
        run_output,
        expected_pr_created,
    ):
        if run_output is not None:
            test_task_run.output = run_output
            test_task_run.save(update_fields=["output"])
        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=status,
            error_message=error_message,
            timed_out_inactivity=timed_out_inactivity,
            timeout_marker=timeout_marker,
            agent_active_at_termination=False,
            end_of_turn_received=True,
            last_agent_heartbeat_at="2026-08-19T10:00:00+00:00",
            seconds_since_last_agent_heartbeat=1800.0,
        )
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        captured = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == expected_event]
        properties = captured[0].kwargs["properties"]
        assert properties["termination_reason"] == expected_reason
        assert properties["error_message"] == (error_message or "")
        assert properties.get("pr_created") is expected_pr_created
        assert properties["agent_active_at_termination"] is False
        assert properties["end_of_turn_received"] is True
        assert properties["last_agent_heartbeat_at"] == "2026-08-19T10:00:00+00:00"
        assert properties["seconds_since_last_agent_heartbeat"] == 1800.0

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "error_type,failure_state,expected_error_type,failed_activity_type,failed_activity_retry_state",
        [
            ("ActivityError", {}, "ActivityError", None, None),
            (None, {}, "unspecified", None, None),
            ("agent_reported", {"failure_error_type": "agent_declined"}, "agent_declined", None, None),
            ("start_to_close", {}, "start_to_close", "get_task_processing_context", "TIMEOUT"),
        ],
    )
    @pytest.mark.parametrize(
        "sandbox_backend,persisted_state,expected_backend",
        [
            (None, {}, None),
            ("modal", {}, "modal"),
            ("hogland", {}, "hogland"),
            (None, {"sandbox_id": "sandbox-example", "sandbox_backend": "hogland"}, "hogland"),
        ],
    )
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    def test_failed_transition_carries_error_type_and_message_tail(
        self,
        mock_capture: MagicMock,
        activity_environment: ActivityEnvironment,
        test_task_run: TaskRun,
        error_type: str | None,
        failure_state: dict[str, str],
        expected_error_type: str,
        failed_activity_type: str | None,
        failed_activity_retry_state: str | None,
        sandbox_backend: str | None,
        persisted_state: dict[str, str],
        expected_backend: str | None,
    ) -> None:
        test_task_run.state = {**persisted_state, **failure_state}
        test_task_run.save(update_fields=["state"])
        error_message = "x" * 1400 + "TypeError: cannot read boot manifest"
        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=TaskRun.Status.FAILED,
            error_message=error_message,
            error_type=error_type,
            sandbox_backend=sandbox_backend,
            failed_activity_type=failed_activity_type,
            failed_activity_retry_state=failed_activity_retry_state,
        )
        async_to_sync(_run_update_task_run_status)(activity_environment, input_data)

        captured = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "task_run_failed"]
        assert len(captured) == 1
        props = captured[0].kwargs["properties"]
        assert props["error_type"] == expected_error_type
        assert len(props["error_message"]) == 500
        assert props["error_message"].endswith("TypeError: cannot read boot manifest")
        assert props.get("sandbox_backend") == expected_backend
        assert props["failed_activity_type"] == failed_activity_type
        assert props["failed_activity_retry_state"] == failed_activity_retry_state
        test_task_run.refresh_from_db()
        assert test_task_run.state.get("failure_error_type") == (expected_error_type if error_type else None)

    @pytest.mark.django_db(transaction=True)
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    def test_repeated_terminal_update_does_not_double_capture(self, mock_capture, activity_environment, test_task_run):
        test_task_run.task.origin_product = Task.OriginProduct.POSTHOG_AI
        test_task_run.task.save(update_fields=["origin_product"])
        input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=TaskRun.Status.COMPLETED)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        completed = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "task_run_completed"]
        assert len(completed) == 1
        chats = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "chat with ai"]
        assert len(chats) == 1

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "origin_product,status,expected_event",
        [
            (Task.OriginProduct.POSTHOG_AI, TaskRun.Status.COMPLETED, "chat with ai"),
            (Task.OriginProduct.POSTHOG_AI, TaskRun.Status.FAILED, "chat with ai failed"),
            (Task.OriginProduct.USER_CREATED, TaskRun.Status.COMPLETED, None),
            (Task.OriginProduct.USER_CREATED, TaskRun.Status.FAILED, None),
        ],
    )
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    def test_posthog_ai_chat_outcome_is_captured_per_origin_and_status(
        self, mock_capture, activity_environment, test_task_run, origin_product, status, expected_event
    ):
        test_task_run.task.origin_product = origin_product
        test_task_run.task.save(update_fields=["origin_product"])

        async_to_sync(activity_environment.run)(
            update_task_run_status,
            UpdateTaskRunStatusInput(
                run_id=str(test_task_run.id),
                status=status,
                error_message="boom" if status == TaskRun.Status.FAILED else None,
            ),
        )

        chats = [c for c in mock_capture.call_args_list if str(c.kwargs.get("event", "")).startswith("chat with ai")]
        if expected_event is None:
            assert chats == []
            return
        assert [c.kwargs["event"] for c in chats] == [expected_event]
        props = chats[0].kwargs["properties"]
        assert props["agent_runtime"] == "sandbox"
        assert props["agent_mode"] is None
        assert props["is_new_conversation"] is True
        if status == TaskRun.Status.FAILED:
            assert props["error_message"] == "boom"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "predecessor_state,run_state,expected_is_new",
        [
            # An earlier run that held a chat continues the conversation.
            ({}, {}, False),
            # An earlier prewarm nobody typed into does not — the next message resumes into a
            # successor, so counting it would report the first real chat as a continuation.
            ({"prewarmed": True, "await_user_message": True}, {}, True),
            # A chat copied from LangGraph is an earlier run that held a chat, so the conversation
            # is continued however little sandbox history it has.
            ({"imported_from": "conversation"}, {}, False),
            (None, {}, True),
        ],
    )
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    def test_prior_history_decides_whether_a_conversation_is_new(
        self, mock_capture, activity_environment, test_task_run, predecessor_state, run_state, expected_is_new
    ):
        test_task_run.task.origin_product = Task.OriginProduct.POSTHOG_AI
        test_task_run.task.save(update_fields=["origin_product"])
        if run_state:
            test_task_run.state = run_state
            test_task_run.save(update_fields=["state", "updated_at"])
        if predecessor_state is not None:
            predecessor = TaskRun.objects.create(
                task=test_task_run.task,
                team=test_task_run.team,
                status=TaskRun.Status.COMPLETED,
                state=predecessor_state,
            )
            # `created_at` is auto_now_add, so pin the ordering rather than trusting two inserts
            # microseconds apart.
            TaskRun.objects.filter(id=predecessor.id).update(created_at=test_task_run.created_at - timedelta(seconds=1))

        async_to_sync(activity_environment.run)(
            update_task_run_status,
            UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=TaskRun.Status.COMPLETED),
        )

        chats = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "chat with ai"]
        assert len(chats) == 1
        assert chats[0].kwargs["properties"]["is_new_conversation"] is expected_is_new

    @pytest.mark.django_db(transaction=True)
    @patch("products.tasks.backend.models.posthoganalytics.capture")
    def test_a_prewarm_nobody_typed_into_is_not_a_chat(self, mock_capture, activity_environment, test_task_run):
        test_task_run.task.origin_product = Task.OriginProduct.POSTHOG_AI
        test_task_run.task.title = ""
        test_task_run.task.description = ""
        test_task_run.task.save(update_fields=["origin_product", "title", "description", "updated_at"])
        test_task_run.state = {"prewarmed": True, "await_user_message": True}
        test_task_run.save(update_fields=["state", "updated_at"])

        async_to_sync(_run_update_task_run_status)(
            activity_environment,
            UpdateTaskRunStatusInput(
                run_id=str(test_task_run.id),
                status=TaskRun.Status.COMPLETED,
                timed_out_inactivity=True,
            ),
        )

        events = [c.kwargs.get("event") for c in mock_capture.call_args_list]
        assert not [e for e in events if str(e).startswith("chat with ai")]
        # Only the chat reading is suppressed — the run still completed, and still reports it.
        assert "task_run_completed" in events

    @pytest.mark.django_db(transaction=True)
    def test_missing_task_run_raises_non_retryable(self, activity_environment):
        # Rows hard-deleted mid-run (team deletion cascade) must fail the workflow fast,
        # not be swallowed as a successful status write.
        non_existent_run_id = "550e8400-e29b-41d4-a716-446655440000"
        input_data = UpdateTaskRunStatusInput(
            run_id=non_existent_run_id,
            status=TaskRun.Status.IN_PROGRESS,
        )
        with pytest.raises(ApplicationError) as exc_info:
            async_to_sync(activity_environment.run)(update_task_run_status, input_data)
        assert exc_info.value.non_retryable is True

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "extra_state,output,expected_delta",
        [
            ({"wizard_head_branch": "posthog/instrumentation-ab12cd"}, None, 1.0),
            ({"wizard_head_branch": "posthog/instrumentation-ab12cd"}, {"pr_url": "https://x/pull/1"}, 0.0),
            ({}, None, 0.0),
        ],
    )
    def test_terminal_status_counts_unbound_wizard_runs(
        self, activity_environment, test_task_run, extra_state, output, expected_delta
    ):
        from prometheus_client import REGISTRY

        test_task_run.state = {**(test_task_run.state or {}), **extra_state}
        if output:
            test_task_run.output = output
        test_task_run.save(update_fields=["state", "output"])
        labels = {"status": "completed"}
        before = REGISTRY.get_sample_value("posthog_tasks_wizard_run_unbound_total", labels) or 0.0

        input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=TaskRun.Status.COMPLETED)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        after = REGISTRY.get_sample_value("posthog_tasks_wizard_run_unbound_total", labels) or 0.0
        assert after == before + expected_delta

    @pytest.mark.django_db(transaction=True)
    def test_terminal_transition_is_counted_once_with_its_failure_reason(self, activity_environment, test_task_run):
        from prometheus_client import REGISTRY

        test_task_run.task.origin_product = Task.OriginProduct.WORKFLOW
        test_task_run.task.save(update_fields=["origin_product"])
        labels = {
            "origin_product": "workflow",
            "run_environment": test_task_run.environment,
            "status": "failed",
            "error_type": "unknown",
            "termination_reason": "timed_out_inactivity",
        }
        before = REGISTRY.get_sample_value("posthog_tasks_task_run_terminal_total", labels) or 0.0

        input_data = UpdateTaskRunStatusInput(
            run_id=str(test_task_run.id),
            status=TaskRun.Status.FAILED,
            error_message="The agent stopped before finishing its turn",
            timed_out_inactivity=True,
        )
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)
        async_to_sync(activity_environment.run)(update_task_run_status, input_data)

        after = REGISTRY.get_sample_value("posthog_tasks_task_run_terminal_total", labels) or 0.0
        assert after == before + 1


class TestRecordRunTokenUsageMetrics:
    def _record(self, activity_environment, **overrides):
        recorded: list = []
        activity_environment.metric_meter = _RecordingMetricMeter(recorded)
        kwargs = {
            "origin_product": "user_created",
            "run_environment": "cloud",
            "rtk_enabled": True,
            "benjamin_enabled": True,
            "model": "gpt-5.6-sol",
            "runtime_adapter": "codex",
            "status": "completed",
            **overrides,
        }
        activity_environment.run(record_run_token_usage, dict(TOKEN_USAGE), **kwargs)
        return recorded

    def test_records_turns_alongside_tokens(self, activity_environment):
        recorded = self._record(activity_environment)

        turns = [entry for entry in recorded if entry[0] == "tasks_run_turns"]
        assert len(turns) == 1
        assert turns[0][1] == 3
        assert turns[0][2]["benjamin_enabled"] == "true"
        assert turns[0][2]["model"] == "gpt-5.6-sol"

    @pytest.mark.parametrize(
        "model, expected",
        [
            ("gpt-5.6-sol", "gpt-5.6-sol"),
            ("Claude-Sonnet-5", "claude-sonnet-5"),
            ("some-unreleased-model", "other"),
            ("", "unknown"),
            (None, "unknown"),
        ],
    )
    def test_model_attribute_is_bounded_to_the_catalogue(self, activity_environment, model, expected):
        recorded = self._record(activity_environment, model=model)

        assert {entry[2]["model"] for entry in recorded} == {expected}

    @pytest.mark.parametrize("benjamin_enabled, expected", [(True, "true"), (False, "false"), (None, "unknown")])
    def test_benjamin_attribute_labels_every_posture(self, activity_environment, benjamin_enabled, expected):
        recorded = self._record(activity_environment, benjamin_enabled=benjamin_enabled)

        assert {entry[2]["benjamin_enabled"] for entry in recorded} == {expected}


@pytest.mark.requires_secrets
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "origin_product,origin_key,wakes,cost_failure,uses_gateway",
    [
        (Task.OriginProduct.WORKFLOW, "job:step:1", True, False, True),
        (Task.OriginProduct.WORKFLOW, "job:step:1", True, True, True),
        (Task.OriginProduct.WORKFLOW, "job:step:1", True, False, False),
        (Task.OriginProduct.USER_CREATED, None, False, False, True),
    ],
)
def test_terminal_transition_wakes_the_workflow_step_that_started_the_run(
    activity_environment: ActivityEnvironment,
    test_task_run: TaskRun,
    origin_product: str,
    origin_key: str | None,
    wakes: bool,
    cost_failure: bool,
    uses_gateway: bool,
) -> None:
    task = test_task_run.task
    task.origin_product = origin_product
    task.origin_key = origin_key
    task.save(update_fields=["origin_product", "origin_key"])
    test_task_run.output = {"final_message": "done"}
    test_task_run.state = (
        {"token_cost": {}, "unprocessed_request_ids": []} if uses_gateway else {"token_cost_incomplete": True}
    )
    test_task_run.save(update_fields=["output", "state"])
    input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=TaskRun.Status.COMPLETED)

    with (
        patch("products.tasks.backend.logic.services.workflow_step_resume.emit_workflow_step_resume") as resume,
        patch("products.tasks.backend.models.posthoganalytics.capture") as capture,
        patch(
            "products.tasks.backend.logic.services.gateway_usage._compute_cost_source",
            side_effect=OperationalError("unavailable") if cost_failure else None,
            return_value=None,
        ),
    ):
        async_to_sync(_run_update_task_run_status)(activity_environment, input_data)
        async_to_sync(_run_update_task_run_status)(activity_environment, input_data)

    assert resume.call_count == (2 if wakes else 0)
    assert sum(call.kwargs.get("event") == "task_run_completed" for call in capture.call_args_list) == 1
    test_task_run.refresh_from_db()
    assert ("compute_cost" in test_task_run.state) is not cost_failure
    if wakes:
        assert resume.call_args.kwargs["origin_key"] == "job:step:1"
        assert resume.call_args.kwargs["status"] == "completed"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "status,wake_target",
    [
        (TaskRun.Status.COMPLETED, "current_app.send_task"),
        (TaskRun.Status.FAILED, "emit_workflow_step_resume"),
    ],
)
def test_terminal_retry_after_wake_failure_wakes_again_and_keeps_finish_time(
    activity_environment, test_task_run, status, wake_target
):
    task = test_task_run.task
    task.origin_product = Task.OriginProduct.WORKFLOW
    task.origin_key = "job:step:1"
    task.save(update_fields=["origin_product", "origin_key"])
    input_data = UpdateTaskRunStatusInput(run_id=str(test_task_run.id), status=status)
    first_attempt_at = timezone.now()

    with patch(
        f"products.tasks.backend.logic.services.workflow_step_resume.{wake_target}",
        side_effect=[RuntimeError("broker down"), None],
    ) as wake:
        with time_machine.travel(first_attempt_at, tick=False), pytest.raises(RuntimeError, match="broker down"):
            async_to_sync(activity_environment.run)(update_task_run_status, input_data)
        test_task_run.refresh_from_db()
        assert test_task_run.status == status
        with time_machine.travel(first_attempt_at + timedelta(minutes=5), tick=False):
            async_to_sync(activity_environment.run)(update_task_run_status, input_data)

    assert wake.call_count == 2
    test_task_run.refresh_from_db()
    assert test_task_run.completed_at == first_attempt_at
