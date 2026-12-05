from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from typing import Any, Literal

from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone as django_timezone

from parameterized import parameterized
from rest_framework.test import APIClient

from posthog.models import Organization, Team
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User

from products.tasks.backend import task_done
from products.tasks.backend.constants import STOPPED_BEFORE_TURN_CLOSED_STATE_KEY
from products.tasks.backend.facade.profiles import TaskProfile
from products.tasks.backend.logic.services.workflow_dispatch import materialize_due_scheduled_task_runs
from products.tasks.backend.models import TASK_RUN_FINISH_REPORT_STATE_KEY, Task, TaskRun, TaskStatusChange
from products.tasks.backend.task_done import TaskDoneError, record_pull_request_outcome
from products.tasks.backend.task_profiles import LOOP, USER
from products.tasks.backend.task_run_sync import sync_task_status, transition

PROFILE = "products.tasks.backend.task_run_sync.find_task_profile"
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

    def test_run_sync_leaves_done_alone(self) -> None:
        self._set_status(Task.Status.DONE, Task.StatusReason.FINISHED)
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.QUEUED)

        sync_task_status(self.task.id)

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.DONE)

    @parameterized.expand(
        [
            ("marks_done", _DONE_ON_TURN_CLOSE, {}, "done", "task_run"),
            ("profile_without_the_opt_in", USER, {}, "idle", None),
            ("stopped_before_the_turn_closed", _DONE_ON_TURN_CLOSE, _STOPPED_EARLY, "idle", None),
            (
                "stopped_after_a_finish_report",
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
        profile: TaskProfile,
        run_state: dict[str, bool],
        status: str,
        done_changed_by: str | None,
    ) -> None:
        self._set_status(Task.Status.RUNNING)
        TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.COMPLETED, state=run_state)

        with patch(PROFILE, return_value=profile):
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

    @patch("products.tasks.backend.models.TaskRun.publish_stream_state_event")
    def test_a_resumed_run_that_closes_its_turn_finishes_the_task(self, _publish) -> None:
        run = TaskRun.objects.create(
            task=self.task, team=self.team, status=TaskRun.Status.COMPLETED, state=dict(_STOPPED_EARLY)
        )
        run.prepare_for_cloud_resume()
        TaskRun.objects.filter(pk=run.pk).update(status=TaskRun.Status.COMPLETED)
        self._set_status(Task.Status.RUNNING)

        with patch(PROFILE, return_value=_DONE_ON_TURN_CLOSE):
            sync_task_status(self.task.id)

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.DONE)

    def test_new_runs_on_a_done_task_are_refused(self) -> None:
        self._set_status(Task.Status.DONE, Task.StatusReason.CLOSED)

        with self.assertRaises(TaskDoneError):
            self.task.create_run()

        self.assertFalse(self.task.runs.exists())

    def test_scheduled_run_on_a_done_task_is_canceled(self) -> None:
        run = self.task.create_run(scheduled_at=django_timezone.now() - timedelta(minutes=1))
        self._set_status(Task.Status.DONE, Task.StatusReason.CLOSED)

        self.assertEqual(materialize_due_scheduled_task_runs(10), 0)

        run.refresh_from_db()
        self.assertEqual(run.status, TaskRun.Status.CANCELLED)

    @parameterized.expand(
        [
            ("one_of_two_merged", LOOP.key, [(PR_ONE, "merged")], "idle", "turn_closed"),
            ("both_merged", LOOP.key, [(PR_ONE, "merged"), (PR_TWO, "merged")], "done", "finished"),
            ("both_closed", LOOP.key, [(PR_ONE, "closed"), (PR_TWO, "closed")], "done", "closed"),
            ("merged_and_closed", LOOP.key, [(PR_ONE, "merged"), (PR_TWO, "closed")], "done", "finished"),
            (
                "reopened_before_the_other_closed",
                LOOP.key,
                [(PR_ONE, "closed"), (PR_ONE, "open"), (PR_TWO, "closed")],
                "idle",
                "turn_closed",
            ),
            ("user_task_both_merged", USER.key, [(PR_ONE, "merged"), (PR_TWO, "merged")], "idle", "turn_closed"),
            ("user_task_both_closed", USER.key, [(PR_ONE, "closed"), (PR_TWO, "closed")], "idle", "turn_closed"),
            ("task_with_no_profile", None, [(PR_ONE, "merged"), (PR_TWO, "merged")], "idle", "turn_closed"),
            ("unregistered_profile", "renamed.profile", [(PR_ONE, "merged"), (PR_TWO, "merged")], "done", "finished"),
        ]
    )
    def test_pull_request_outcomes_finish_the_task_once_every_pr_is_done(
        self,
        _name: str,
        profile: str | None,
        events: list[tuple[str, Literal["merged", "closed", "open"]]],
        status: str,
        reason: str,
    ) -> None:
        Task.objects.filter(pk=self.task.pk).update(
            profile=profile,
            status=Task.Status.IDLE,
            status_reason=Task.StatusReason.TURN_CLOSED,
            pr_urls=[PR_ONE, PR_TWO],
        )

        for url, state in events:
            record_pull_request_outcome(self.task.id, url, state=state)

        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.status_reason), (status, reason))

    @parameterized.expand(
        [
            ("closes_idle_task", USER.key, Task.Status.IDLE, False, 200, "done"),
            ("already_done", USER.key, Task.Status.DONE, False, 200, "done"),
            ("task_with_no_profile", None, Task.Status.IDLE, False, 400, "idle"),
            ("running_task", USER.key, Task.Status.RUNNING, False, 409, "running"),
            ("handed_off_mid_request", USER.key, Task.Status.IDLE, True, 404, "idle"),
        ]
    )
    def test_close_endpoint(
        self, _name: str, profile: str | None, current: str, handed_off_mid_request: bool, code: int, status: str
    ) -> None:
        Task.objects.filter(pk=self.task.pk).update(profile=profile)
        self._set_status(current)
        new_owner = User.objects.create(email="new-owner@example.com")
        client = APIClient()
        client.force_login(self.user)
        mark_done = task_done.mark_done

        def hand_off_then_mark_done(*args: Any, **kwargs: Any) -> bool:
            Task.objects.filter(pk=self.task.pk).update(created_by=new_owner)
            return mark_done(*args, **kwargs)

        with (
            patch.object(task_done, "mark_done", side_effect=hand_off_then_mark_done)
            if handed_off_mid_request
            else nullcontext()
        ):
            response = client.post(f"/api/projects/{self.team.id}/tasks/{self.task.id}/close/")

        self.assertEqual(response.status_code, code)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, status)
