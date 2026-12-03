from django.test import TestCase

from posthog.models import Organization, Team

from products.tasks.backend.facade.api import backfill_task_ownership_version
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY


class TestBackfillTaskOwnershipVersion(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.team = Team.objects.create(organization=Organization.objects.create(name="Org"), name="Team")

    def _task(self, state: dict, **columns: str) -> Task:
        return Task.objects.create(
            team=self.team,
            title="Task",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
            state=state,
            **columns,
        )

    def _run(self, task: Task, state: dict) -> TaskRun:
        return TaskRun.objects.create(task=task, team=self.team, state=state)

    def test_fills_handed_off_tasks_and_their_runs_from_state(self) -> None:
        handed_off = self._task({TASK_OWNERSHIP_VERSION_STATE_KEY: "second-owner"})
        run_before_handoff = self._run(handed_off, {})
        run_of_first_owner = self._run(handed_off, {TASK_OWNERSHIP_VERSION_STATE_KEY: "first-owner"})
        run_of_second_owner = self._run(handed_off, {TASK_OWNERSHIP_VERSION_STATE_KEY: "second-owner"})
        never_handed_off = self._task({})
        already_filled = self._task(
            {TASK_OWNERSHIP_VERSION_STATE_KEY: "in-state"}, stored_ownership_version="in-column"
        )

        self.assertEqual(sum(batch.tasks for batch in backfill_task_ownership_version(batch_size=1)), 1)
        self.assertEqual(sum(batch.tasks for batch in backfill_task_ownership_version()), 0)

        self.assertEqual(
            [
                Task.objects.get(pk=task.pk).stored_ownership_version
                for task in (handed_off, never_handed_off, already_filled)
            ],
            ["second-owner", None, "in-column"],
        )
        self.assertEqual(
            [
                TaskRun.objects.get(pk=run.pk).stored_ownership_version
                for run in (run_before_handoff, run_of_first_owner, run_of_second_owner)
            ],
            [None, "first-owner", "second-owner"],
        )

    def test_dry_run_counts_without_writing(self) -> None:
        task = self._task({TASK_OWNERSHIP_VERSION_STATE_KEY: "owner"})

        self.assertEqual(sum(batch.tasks for batch in backfill_task_ownership_version(dry_run=True)), 1)

        task.refresh_from_db()
        self.assertIsNone(task.stored_ownership_version)
