from datetime import UTC, datetime, timedelta
from io import StringIO
from uuid import UUID

import pytest
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.models import Organization, Team

from products.tasks.backend.constants import SNAPSHOT_PENDING_DELETE_STATE_KEY
from products.tasks.backend.logic.services.resume_snapshot_cleanup import (
    StaleSnapshots,
    TaskRunSnapshot,
    mark_stale_snapshots_for_delete,
    select_stale_snapshots,
)
from products.tasks.backend.models import Task, TaskRun

CUTOFF = datetime(2026, 1, 31, tzinfo=UTC)
STALE = CUTOFF - timedelta(days=1)
FRESH = CUTOFF + timedelta(days=1)
SANDBOX_CLASS = "products.tasks.backend.logic.services.resume_snapshot_cleanup.get_sandbox_class"


def _run(number: int, snapshot: str | None, *, updated_at: datetime = STALE, is_live: bool = False) -> TaskRunSnapshot:
    return TaskRunSnapshot(
        run_id=UUID(int=number), is_live=is_live, updated_at=updated_at, snapshot_external_id=snapshot
    )


class TestSelectStaleSnapshots(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "carried_snapshot_is_listed_once",
                [_run(10, "im-old"), _run(11, "im-old"), _run(12, "im-new"), _run(13, None)],
                StaleSnapshots(
                    run_ids=(UUID(int=10), UUID(int=11), UUID(int=12)), snapshot_external_ids=("im-old", "im-new")
                ),
            ),
            ("fresh_run_keeps_every_snapshot", [_run(10, "im-old"), _run(11, "im-new", updated_at=FRESH)], None),
            ("live_run_keeps_every_snapshot", [_run(10, "im-old"), _run(11, "im-old", is_live=True)], None),
            ("fresh_run_without_a_snapshot_keeps_them", [_run(10, "im-old"), _run(11, None, updated_at=FRESH)], None),
            ("live_run_without_a_snapshot_keeps_them", [_run(10, "im-old"), _run(11, None, is_live=True)], None),
            ("task_without_snapshots", [_run(10, None)], None),
        ]
    )
    def test_select_stale_snapshots(
        self, _name: str, task_runs: list[TaskRunSnapshot], expected: StaleSnapshots | None
    ) -> None:
        assert select_stale_snapshots(task_runs, cutoff=CUTOFF) == expected


class TestDeleteStaleResumeSnapshots(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.team = Team.objects.create(organization=Organization.objects.create(name="Org"), name="Team")
        self.stale_updated_at = timezone.now() - timedelta(days=40)

    def _stale_run(self, task: Task, state: dict, **fields: object) -> TaskRun:
        run = TaskRun.objects.create(team=self.team, task=task, status=TaskRun.Status.COMPLETED, state=state, **fields)
        TaskRun.objects.filter(id=run.id).update(updated_at=self.stale_updated_at)
        return run

    @parameterized.expand([("live_run", ["--live-run"], ["im-stale"]), ("default_lists_only", [], [])])
    def test_command_deletes_only_stale_snapshots_on_a_live_run(
        self, _name: str, flags: list[str], expected_deleted: list[str]
    ) -> None:
        stale_run = self._stale_run(
            Task.objects.create(team=self.team, title="Stale", json_schema={"type": "object"}),
            {"snapshot_external_id": "im-stale", "snapshot_mount_path": "/tmp/workspace", "mode": "interactive"},
            output={"result": "done"},
        )
        fresh_run = TaskRun.objects.create(
            team=self.team,
            task=Task.objects.create(team=self.team, title="Fresh"),
            status=TaskRun.Status.COMPLETED,
            state={"snapshot_external_id": "im-fresh"},
        )
        deleted: list[str] = []
        tracked_results: list[TaskRun] = []

        with (
            patch(SANDBOX_CLASS) as get_sandbox_class,
            patch.object(TaskRun, "track_structured_result", tracked_results.append),
        ):
            get_sandbox_class.return_value.delete_snapshot.side_effect = deleted.append
            call_command("delete_stale_resume_snapshots", *flags, stdout=StringIO())

        stale_run.refresh_from_db()
        fresh_run.refresh_from_db()
        assert deleted == expected_deleted
        assert ("snapshot_external_id" in stale_run.state) is (not expected_deleted)
        assert SNAPSHOT_PENDING_DELETE_STATE_KEY not in stale_run.state
        assert stale_run.state["mode"] == "interactive"
        assert tracked_results == []
        assert stale_run.updated_at == self.stale_updated_at
        assert fresh_run.state == {"snapshot_external_id": "im-fresh"}

    def test_team_id_limits_the_cleanup_to_that_team(self) -> None:
        other_team = Team.objects.create(organization=Organization.objects.create(name="Other"), name="Other")
        self._stale_run(Task.objects.create(team=self.team, title="Mine"), {"snapshot_external_id": "im-mine"})
        other_run = TaskRun.objects.create(
            team=other_team,
            task=Task.objects.create(team=other_team, title="Theirs"),
            status=TaskRun.Status.COMPLETED,
            state={"snapshot_external_id": "im-theirs"},
        )
        TaskRun.objects.filter(id=other_run.id).update(updated_at=self.stale_updated_at)
        deleted: list[str] = []

        with patch(SANDBOX_CLASS) as get_sandbox_class:
            get_sandbox_class.return_value.delete_snapshot.side_effect = deleted.append
            call_command(
                "delete_stale_resume_snapshots", "--live-run", "--team-id", str(self.team.id), stdout=StringIO()
            )

        other_run.refresh_from_db()
        assert deleted == ["im-mine"]
        assert other_run.state == {"snapshot_external_id": "im-theirs"}

    def test_a_task_resumed_after_the_scan_keeps_its_snapshot(self) -> None:
        task = Task.objects.create(team=self.team, title="Resumed")
        stale_run = self._stale_run(task, {"snapshot_external_id": "im-stale"})
        TaskRun.objects.create(team=self.team, task=task, status=TaskRun.Status.QUEUED, state={})

        assert mark_stale_snapshots_for_delete(task.id, cutoff=timezone.now() - timedelta(days=30)) == ()

        stale_run.refresh_from_db()
        assert stale_run.state == {"snapshot_external_id": "im-stale"}

    def test_a_snapshot_the_provider_did_not_delete_is_retried_on_the_next_run(self) -> None:
        run = self._stale_run(Task.objects.create(team=self.team, title="Stale"), {"snapshot_external_id": "im-stuck"})
        deleted: list[str] = []

        with patch(SANDBOX_CLASS) as get_sandbox_class:
            get_sandbox_class.return_value.delete_snapshot.side_effect = RuntimeError("provider unavailable")
            with pytest.raises(CommandError, match="im-stuck"):
                call_command("delete_stale_resume_snapshots", "--live-run", stdout=StringIO())
            run.refresh_from_db()
            assert run.state == {SNAPSHOT_PENDING_DELETE_STATE_KEY: "im-stuck"}

            get_sandbox_class.return_value.delete_snapshot.side_effect = deleted.append
            call_command("delete_stale_resume_snapshots", "--live-run", stdout=StringIO())

        run.refresh_from_db()
        assert deleted == ["im-stuck"]
        assert run.state == {}
