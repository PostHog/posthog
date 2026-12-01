from datetime import UTC, datetime, timedelta
from io import StringIO
from uuid import UUID

from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.models import Organization, Team

from products.tasks.backend.logic.services.resume_snapshot_cleanup import (
    SnapshotRun,
    TaskSnapshots,
    forget_deleted_snapshots,
    select_stale_task_snapshots,
)
from products.tasks.backend.models import Task, TaskRun

CUTOFF = datetime(2026, 1, 31, tzinfo=UTC)
STALE = CUTOFF - timedelta(days=1)
FRESH = CUTOFF + timedelta(days=1)
TASK_A = UUID(int=1)
TASK_B = UUID(int=2)


def _run(
    number: int, task_id: UUID, snapshot: str, *, updated_at: datetime = STALE, is_live: bool = False
) -> SnapshotRun:
    return SnapshotRun(
        run_id=UUID(int=number), task_id=task_id, is_live=is_live, updated_at=updated_at, snapshot_external_id=snapshot
    )


class TestSelectStaleTaskSnapshots(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "carried_snapshot_is_listed_once",
                [_run(10, TASK_A, "im-old"), _run(11, TASK_A, "im-old"), _run(12, TASK_A, "im-new")],
                [
                    TaskSnapshots(
                        task_id=TASK_A,
                        run_ids=(UUID(int=10), UUID(int=11), UUID(int=12)),
                        snapshot_external_ids=("im-old", "im-new"),
                    )
                ],
            ),
            (
                "one_fresh_run_keeps_every_snapshot_of_the_task",
                [_run(10, TASK_A, "im-old"), _run(11, TASK_A, "im-new", updated_at=FRESH)],
                [],
            ),
            (
                "one_live_run_keeps_every_snapshot_of_the_task",
                [_run(10, TASK_A, "im-old"), _run(11, TASK_A, "im-old", is_live=True)],
                [],
            ),
            (
                "tasks_are_judged_separately",
                [_run(10, TASK_A, "im-a"), _run(20, TASK_B, "im-b", updated_at=FRESH)],
                [TaskSnapshots(task_id=TASK_A, run_ids=(UUID(int=10),), snapshot_external_ids=("im-a",))],
            ),
        ]
    )
    def test_select_stale_task_snapshots(
        self, _name: str, runs: list[SnapshotRun], expected: list[TaskSnapshots]
    ) -> None:
        assert select_stale_task_snapshots(runs, cutoff=CUTOFF) == expected


class TestDeleteStaleResumeSnapshotsCommand(TestCase):
    @parameterized.expand([("live_run", ["--live-run"], ["im-stale"]), ("default_lists_only", [], [])])
    def test_command_deletes_only_stale_snapshots_on_a_live_run(
        self, _name: str, flags: list[str], expected_deleted: list[str]
    ) -> None:
        team = Team.objects.create(organization=Organization.objects.create(name="Org"), name="Team")
        stale_run = TaskRun.objects.create(
            team=team,
            task=Task.objects.create(team=team, title="Stale", json_schema={"type": "object"}),
            status=TaskRun.Status.COMPLETED,
            output={"result": "done"},
            state={"snapshot_external_id": "im-stale", "snapshot_mount_path": "/tmp/workspace", "mode": "interactive"},
        )
        stale_updated_at = timezone.now() - timedelta(days=40)
        TaskRun.objects.filter(id=stale_run.id).update(updated_at=stale_updated_at)
        fresh_run = TaskRun.objects.create(
            team=team,
            task=Task.objects.create(team=team, title="Fresh"),
            status=TaskRun.Status.COMPLETED,
            state={"snapshot_external_id": "im-fresh"},
        )
        deleted: list[str] = []
        tracked_results: list[TaskRun] = []

        with (
            patch(
                "products.tasks.backend.logic.services.resume_snapshot_cleanup.get_sandbox_class"
            ) as get_sandbox_class,
            patch.object(TaskRun, "track_structured_result", tracked_results.append),
        ):
            get_sandbox_class.return_value.delete_snapshot.side_effect = deleted.append
            call_command("delete_stale_resume_snapshots", *flags, stdout=StringIO())

        stale_run.refresh_from_db()
        fresh_run.refresh_from_db()
        assert deleted == expected_deleted
        assert ("snapshot_external_id" in stale_run.state) is (not expected_deleted)
        assert stale_run.state["mode"] == "interactive"
        assert tracked_results == []
        assert stale_run.updated_at == stale_updated_at
        assert fresh_run.state == {"snapshot_external_id": "im-fresh"}

    def test_forget_deleted_snapshots_keeps_a_snapshot_that_was_not_deleted(self) -> None:
        team = Team.objects.create(organization=Organization.objects.create(name="Org"), name="Team")
        run = TaskRun.objects.create(
            team=team, task=Task.objects.create(team=team, title="Resumed"), state={"snapshot_external_id": "im-new"}
        )

        forget_deleted_snapshots(run.id, ("im-old",))

        run.refresh_from_db()
        assert run.state == {"snapshot_external_id": "im-new"}
