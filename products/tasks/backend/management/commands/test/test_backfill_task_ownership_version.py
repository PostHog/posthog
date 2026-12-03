from django.test import TestCase

from parameterized import parameterized

from posthog.models import Organization, Team

from products.tasks.backend.facade.api import backfill_task_ownership_version
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY


class TestBackfillTaskOwnershipVersion(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.team = Team.objects.create(organization=Organization.objects.create(name="Org"), name="Team")

    def _task(self, state: dict, **columns: str | None) -> Task:
        return Task.objects.create(
            team=self.team,
            title="Task",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
            state=state,
            **columns,
        )

    def _run(self, task: Task, state: dict, **columns: str) -> TaskRun:
        return TaskRun.objects.create(task=task, team=self.team, state=state, **columns)

    def test_fills_handed_off_tasks_and_their_runs_from_state(self) -> None:
        handed_off = self._task({TASK_OWNERSHIP_VERSION_STATE_KEY: "second-owner"})
        run_before_handoff = self._run(handed_off, {})
        run_of_first_owner = self._run(handed_off, {TASK_OWNERSHIP_VERSION_STATE_KEY: "first-owner"})
        run_of_second_owner = self._run(handed_off, {TASK_OWNERSHIP_VERSION_STATE_KEY: "second-owner"})
        run_with_column_behind_state = self._run(
            handed_off, {TASK_OWNERSHIP_VERSION_STATE_KEY: "second-owner"}, stored_ownership_version="first-owner"
        )
        never_handed_off = self._task({})
        already_filled = self._task({TASK_OWNERSHIP_VERSION_STATE_KEY: "owner"}, stored_ownership_version="owner")
        column_behind_state = self._task(
            {TASK_OWNERSHIP_VERSION_STATE_KEY: "in-state"}, stored_ownership_version="in-column"
        )

        self.assertEqual(sum(batch.tasks for batch in backfill_task_ownership_version(batch_size=1)), 2)
        self.assertEqual(sum(batch.tasks for batch in backfill_task_ownership_version()), 0)

        self.assertEqual(
            [
                Task.objects.get(pk=task.pk).stored_ownership_version
                for task in (handed_off, never_handed_off, already_filled, column_behind_state)
            ],
            ["second-owner", None, "owner", "in-state"],
        )
        self.assertEqual(
            [
                TaskRun.objects.get(pk=run.pk).stored_ownership_version
                for run in (run_before_handoff, run_of_first_owner, run_of_second_owner, run_with_column_behind_state)
            ],
            [None, "first-owner", "second-owner", "second-owner"],
        )

    @parameterized.expand([("column_not_filled", None), ("column_behind_state", "previous-owner")])
    def test_dry_run_counts_without_writing(self, _name: str, in_column: str | None) -> None:
        task = self._task({TASK_OWNERSHIP_VERSION_STATE_KEY: "owner"}, stored_ownership_version=in_column)

        self.assertEqual(sum(batch.tasks for batch in backfill_task_ownership_version(dry_run=True)), 1)

        task.refresh_from_db()
        self.assertEqual(task.stored_ownership_version, in_column)
