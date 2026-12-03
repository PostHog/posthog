from datetime import UTC, datetime

from django.test import TestCase

from posthog.models import Organization, Team

from products.tasks.backend.facade.api import backfill_task_options
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.state_accessors import TaskOptions

EARLIER = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
LATER = datetime(2026, 1, 1, 10, 5, tzinfo=UTC)


class TestBackfillTaskOptions(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.team = Team.objects.create(organization=Organization.objects.create(name="Org"), name="Team")

    def _task(self, *run_states: dict, options: dict | None = None) -> Task:
        task = Task.objects.create(
            team=self.team,
            title="Task",
            description="d",
            origin_product=Task.OriginProduct.USER_CREATED,
            options=options,
        )
        for created_at, state in zip((EARLIER, LATER), run_states):
            run = TaskRun.objects.create(task=task, team=self.team, state=state)
            TaskRun.objects.filter(pk=run.pk).update(created_at=created_at)
        return task

    def _options(self, task: Task) -> dict | None:
        return Task.objects.get(pk=task.pk).options

    def test_writes_each_task_the_settings_of_its_latest_started_run(self) -> None:
        latest_run_wins = self._task({"model": "first"}, {"model": "second", "reasoning_effort": "high"})
        waiting_warm_run_is_skipped = self._task({"model": "started"}, {"model": "warm", "await_user_message": True})
        keeps_what_the_caller_passed = self._task({"model": "run"}, options={"github_access": "read", "model": None})
        no_runs = self._task()
        up_to_date = self._task({"model": "same"}, options=TaskOptions.settings_of({"model": "same"}))
        run_of_another_team_is_skipped = self._task(
            {"model": "ours"}, options=TaskOptions.settings_of({"model": "theirs"})
        )
        another_team = Team.objects.create(organization=self.team.organization, name="Another team")
        moved_run = TaskRun.objects.create(
            task=run_of_another_team_is_skipped, team=another_team, state={"model": "theirs"}
        )
        TaskRun.objects.filter(pk=moved_run.pk).update(created_at=LATER)

        self.assertEqual(sum(batch.tasks for batch in backfill_task_options(batch_size=2)), 4)
        self.assertEqual(sum(batch.tasks for batch in backfill_task_options()), 0)

        self.assertEqual(
            self._options(latest_run_wins), TaskOptions.settings_of({"model": "second", "reasoning_effort": "high"})
        )
        self.assertEqual(self._options(waiting_warm_run_is_skipped), TaskOptions.settings_of({"model": "started"}))
        self.assertEqual(
            self._options(keeps_what_the_caller_passed),
            {"github_access": "read", **TaskOptions.settings_of({"model": "run"})},
        )
        self.assertIsNone(self._options(no_runs))
        self.assertEqual(self._options(up_to_date), TaskOptions.settings_of({"model": "same"}))
        self.assertEqual(self._options(run_of_another_team_is_skipped), TaskOptions.settings_of({"model": "ours"}))

    def test_dry_run_counts_without_writing(self) -> None:
        task = self._task({"model": "run"})

        self.assertEqual(sum(batch.tasks for batch in backfill_task_options(dry_run=True)), 1)

        self.assertIsNone(self._options(task))
