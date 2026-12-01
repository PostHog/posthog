from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from typing import Literal

from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.utils import timezone as django_timezone

from celery.exceptions import Retry
from parameterized import parameterized
from rest_framework.test import APIClient

from posthog.models import Organization, Team
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User

from products.tasks.backend.constants import STOPPED_BEFORE_TURN_CLOSED_STATE_KEY
from products.tasks.backend.facade.cancellation import stop_runs_from_before_no_data_access
from products.tasks.backend.facade.profiles import TaskProfile
from products.tasks.backend.logic.services.workflow_dispatch import materialize_due_scheduled_task_runs
from products.tasks.backend.models import (
    NO_DATA_ACCESS_STATE_KEY,
    TASK_RUN_FINISH_REPORT_STATE_KEY,
    Task,
    TaskRun,
    TaskStatusChange,
)
from products.tasks.backend.task_done import TaskDoneError, TaskPredatesNoDataAccessError, record_pull_request_outcome
from products.tasks.backend.task_profiles import USER
from products.tasks.backend.task_run_sync import (
    DONE_RETRY_SECONDS,
    DONE_RETRY_TASK,
    DoneMode,
    done_mode,
    sync_task_status,
    transition,
)
from products.tasks.backend.tasks.tasks import finish_task_after_closed_turn

PAYLOAD = "products.tasks.backend.task_run_sync.posthoganalytics.get_feature_flag_payload"
PROFILE = "products.tasks.backend.task_run_sync.find_task_profile"
SEND_TASK = "products.tasks.backend.task_run_sync.current_app.send_task"
PR_ONE = "https://github.com/posthog/posthog/pull/1"
PR_TWO = "https://github.com/posthog/posthog/pull/2"
_DONE_ON_TURN_CLOSE = replace(USER, done_on_turn_close=True)
_STOPPED_EARLY = {STOPPED_BEFORE_TURN_CLOSED_STATE_KEY: True}


class TestTaskDone(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Org")
        self.team = Team.objects.create(organization=self.organization, name="Team")
        self.user = User.objects.create(email="done@example.com")
        OrganizationMembership.objects.create(organization=self.organization, user=self.user)
        self.task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Task",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
            profile=USER.key,
        )

    def _set_status(self, status: str, reason: str | None = None) -> None:
        Task.objects.filter(pk=self.task.pk).update(status=status, status_reason=reason)
        self.task.refresh_from_db()

    def _mode(self, mode: str | None):
        return patch(PAYLOAD, return_value=None if mode is None else {USER.key: mode})

    @parameterized.expand(
        [
            ("dict_payload", {"user": "enforce"}, DoneMode.ENFORCE),
            ("json_payload", '{"user": "shadow"}', DoneMode.SHADOW),
            ("other_profile_only", {"signals": "enforce"}, DoneMode.OFF),
            ("unknown_value", {"user": "maybe"}, DoneMode.OFF),
            ("unresolved", None, None),
        ]
    )
    def test_done_mode_reads_the_profile_from_the_payload(
        self, _name: str, payload: object, expected: str | None
    ) -> None:
        with patch(PAYLOAD, return_value=payload):
            self.assertEqual(done_mode(USER.key, self.team.id), expected)

    def test_done_mode_is_cached_per_team_and_profile(self) -> None:
        with patch(PAYLOAD, return_value={"user": "enforce"}) as payload:
            done_mode(USER.key, self.team.id)
            self.assertEqual(done_mode(USER.key, self.team.id), DoneMode.ENFORCE)

        self.assertEqual(payload.call_count, 1)

    @parameterized.expand(
        [
            ("idle_to_done", Task.Status.IDLE, Task.Status.DONE, Task.StatusReason.CLOSED, True),
            ("done_is_final", Task.Status.DONE, Task.Status.QUEUED, None, False),
            ("idle_cannot_run_without_queue", Task.Status.IDLE, Task.Status.RUNNING, None, False),
        ]
    )
    def test_transition_follows_the_table(
        self, _name: str, current: str, to: str, reason: str | None, moved: bool
    ) -> None:
        self._set_status(current)

        self.assertEqual(transition(self.task.id, to, reason=reason, actor="test"), moved)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, to if moved else current)

    def test_transition_refuses_a_reason_that_does_not_fit(self) -> None:
        self._set_status(Task.Status.IDLE)

        with self.assertRaises(ValueError):
            transition(self.task.id, Task.Status.DONE, reason=Task.StatusReason.TURN_CLOSED, actor="test")

    @parameterized.expand(
        [
            ("enforce", "enforce", "done"),
            ("shadow", "shadow", "done"),
            ("unresolved", None, "done"),
            ("off", "off", "queued"),
        ]
    )
    def test_run_sync_leaves_done_alone_unless_explicitly_off(
        self, _name: str, mode: str | None, expected: str
    ) -> None:
        self._set_status(Task.Status.DONE, Task.StatusReason.FINISHED)
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.QUEUED)

        with self._mode(mode):
            sync_task_status(self.task.id)

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, expected)

    @parameterized.expand(
        [
            ("enforce_marks_done", "enforce", _DONE_ON_TURN_CLOSE, {}, "done", "task_run"),
            ("shadow_only_records", "shadow", _DONE_ON_TURN_CLOSE, {}, "idle", "shadow:task_run"),
            ("off_does_nothing", "off", _DONE_ON_TURN_CLOSE, {}, "idle", None),
            ("stopped_before_the_turn_closed", "enforce", _DONE_ON_TURN_CLOSE, _STOPPED_EARLY, "idle", None),
            (
                "stopped_after_a_finish_report",
                "enforce",
                replace(USER, finish_tool=True),
                {**_STOPPED_EARLY, TASK_RUN_FINISH_REPORT_STATE_KEY: True},
                "done",
                "task_run",
            ),
        ]
    )
    def test_turn_close_finishes_done_on_turn_close_profiles(
        self,
        _name: str,
        mode: str,
        profile: TaskProfile,
        run_state: dict[str, bool],
        status: str,
        done_changed_by: str | None,
    ) -> None:
        self._set_status(Task.Status.RUNNING)
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.COMPLETED, state=run_state)

        with (
            self._mode(mode),
            patch("products.tasks.backend.task_run_sync.find_task_profile", return_value=profile),
        ):
            sync_task_status(self.task.id)

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, status)
        done_change = (
            TaskStatusChange.objects.for_team(self.team.id)
            .filter(task=self.task, status=Task.Status.DONE)
            .values_list("changed_by", flat=True)
            .first()
        )
        self.assertEqual(done_change, done_changed_by)

    @parameterized.expand(
        [
            ("later_lookup_enforces", "enforce", "done"),
            ("later_lookup_still_fails", None, "idle"),
        ]
    )
    def test_turn_close_retries_the_finish_after_a_failed_flag_lookup(
        self, _name: str, later_mode: str | None, status: str
    ) -> None:
        self._set_status(Task.Status.RUNNING)
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.COMPLETED)

        with self._mode(None), patch(PROFILE, return_value=_DONE_ON_TURN_CLOSE), patch(SEND_TASK) as send_task:
            sync_task_status(self.task.id)

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "idle")
        send_task.assert_called_once_with(DONE_RETRY_TASK, args=[str(self.task.id)], countdown=DONE_RETRY_SECONDS)

        cache.clear()
        with (
            self._mode(later_mode),
            patch(PROFILE, return_value=_DONE_ON_TURN_CLOSE),
            nullcontext() if later_mode else self.assertRaises(Retry),
        ):
            finish_task_after_closed_turn(str(self.task.id))

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, status)

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_a_resumed_run_that_closes_its_turn_finishes_the_task(self, _publish) -> None:
        run = TaskRun.objects.create(
            task=self.task, team=self.team, status=TaskRun.Status.COMPLETED, state=dict(_STOPPED_EARLY)
        )
        run.prepare_for_cloud_resume()
        TaskRun.objects.filter(pk=run.pk).update(status=TaskRun.Status.COMPLETED)
        self._set_status(Task.Status.RUNNING)

        with (
            self._mode("enforce"),
            patch("products.tasks.backend.task_run_sync.find_task_profile", return_value=_DONE_ON_TURN_CLOSE),
        ):
            sync_task_status(self.task.id)

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.DONE)

    @parameterized.expand([("enforce", "enforce", True), ("unresolved", None, True), ("off", "off", False)])
    def test_new_runs_on_a_done_task_are_refused_unless_explicitly_off(
        self, _name: str, mode: str | None, refused: bool
    ) -> None:
        self._set_status(Task.Status.DONE, Task.StatusReason.CLOSED)
        open_savepoints = len(connection.savepoint_ids)
        savepoints_at_flag_read: list[int] = []

        def read_payload(*_args: object, **_kwargs: object) -> dict[str, str] | None:
            savepoints_at_flag_read.append(len(connection.savepoint_ids))
            return None if mode is None else {USER.key: mode}

        with patch(PAYLOAD, side_effect=read_payload):
            if refused:
                with self.assertRaises(TaskDoneError):
                    self.task.create_run()
            else:
                self.task.create_run()

        self.assertEqual(self.task.runs.exists(), not refused)
        self.assertEqual(savepoints_at_flag_read, [open_savepoints])

    def test_no_data_access_refuses_new_runs_on_a_task_from_before_the_switch(self) -> None:
        earlier_run = self.task.create_run()
        TaskRun.objects.filter(pk=earlier_run.pk).update(status=TaskRun.Status.COMPLETED)
        Organization.objects.filter(pk=self.organization.pk).update(ai_data_access="metadata_only")
        fresh_task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Fresh",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
            profile=USER.key,
        )

        with self.assertRaises(TaskPredatesNoDataAccessError):
            self.task.create_run()
        fresh_run = fresh_task.create_run()
        TaskRun.objects.filter(pk=fresh_run.pk).update(status=TaskRun.Status.COMPLETED)
        follow_up = fresh_task.create_run()

        self.assertEqual(self.task.runs.count(), 1)
        self.assertEqual(follow_up.state[NO_DATA_ACCESS_STATE_KEY], "metadata_only")

    def test_turning_on_no_data_access_stops_only_live_runs_from_before_the_switch(self) -> None:
        earlier_run = self.task.create_run()
        Organization.objects.filter(pk=self.organization.pk).update(ai_data_access="metadata_only")
        fresh_task = Task.objects.create(
            team=self.team,
            created_by=self.user,
            title="Fresh",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
            profile=USER.key,
        )
        fresh_task.create_run()

        with patch(
            "products.tasks.backend.facade.cancellation.cancel_task_run", return_value=("accepted", None)
        ) as cancel:
            stopped = stop_runs_from_before_no_data_access(str(self.organization.id))

        self.assertEqual(stopped, 1)
        self.assertEqual([call.args[0] for call in cancel.call_args_list], [earlier_run.id])

    def test_scheduled_run_on_a_done_task_is_canceled(self) -> None:
        run = self.task.create_run(scheduled_at=django_timezone.now() - timedelta(minutes=1))
        self._set_status(Task.Status.DONE, Task.StatusReason.CLOSED)

        with self._mode("enforce"):
            self.assertEqual(materialize_due_scheduled_task_runs(10), 0)

        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.CANCELLED)

    @parameterized.expand(
        [
            ("one_of_two_merged", [(PR_ONE, "merged")], "idle", "turn_closed"),
            ("both_merged", [(PR_ONE, "merged"), (PR_TWO, "merged")], "done", "finished"),
            ("both_closed", [(PR_ONE, "closed"), (PR_TWO, "closed")], "done", "closed"),
            ("merged_and_closed", [(PR_ONE, "merged"), (PR_TWO, "closed")], "done", "finished"),
            (
                "reopened_before_the_other_closed",
                [(PR_ONE, "closed"), (PR_ONE, "open"), (PR_TWO, "closed")],
                "idle",
                "turn_closed",
            ),
        ]
    )
    def test_pull_request_outcomes_finish_the_task_once_every_pr_is_done(
        self, _name: str, events: list[tuple[str, Literal["merged", "closed", "open"]]], status: str, reason: str
    ) -> None:
        Task.objects.filter(pk=self.task.pk).update(
            status=Task.Status.IDLE, status_reason=Task.StatusReason.TURN_CLOSED, pr_urls=[PR_ONE, PR_TWO]
        )

        with self._mode("enforce"):
            for url, state in events:
                record_pull_request_outcome(self.task.id, url, state=state)

        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.status_reason), (status, reason))

    @parameterized.expand([("once", 1), ("repeated", 3)])
    def test_shadow_done_is_recorded_once(self, _name: str, calls: int) -> None:
        Task.objects.filter(pk=self.task.pk).update(
            status=Task.Status.IDLE, status_reason=Task.StatusReason.TURN_CLOSED, pr_urls=[PR_ONE]
        )

        with self._mode("shadow"):
            for _ in range(calls):
                record_pull_request_outcome(self.task.id, PR_ONE, state="merged")

        shadow_rows = TaskStatusChange.objects.for_team(self.team.id).filter(
            task=self.task, status=Task.Status.DONE, changed_by__startswith="shadow:"
        )
        self.assertEqual(shadow_rows.count(), 1)

    @parameterized.expand(
        [
            ("closes_idle_task", "enforce", Task.Status.IDLE, False, 200, "done"),
            ("already_done", "enforce", Task.Status.DONE, False, 200, "done"),
            ("not_enabled", "off", Task.Status.IDLE, False, 400, "idle"),
            ("running_task", "enforce", Task.Status.RUNNING, False, 409, "running"),
            ("handed_off_mid_request", "enforce", Task.Status.IDLE, True, 404, "idle"),
        ]
    )
    def test_close_endpoint(
        self, _name: str, mode: str, current: str, handed_off_mid_request: bool, code: int, status: str
    ) -> None:
        self._set_status(current)
        new_owner = User.objects.create(email="new-owner@example.com")
        client = APIClient()
        client.force_login(self.user)

        def flag_payload(*args: object, **kwargs: object) -> dict[str, str]:
            if handed_off_mid_request:
                Task.objects.filter(pk=self.task.pk).update(created_by=new_owner)
            return {USER.key: mode}

        with patch(PAYLOAD, side_effect=flag_payload):
            response = client.post(f"/api/projects/{self.team.id}/tasks/{self.task.id}/close/")

        self.assertEqual(response.status_code, code)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, status)
