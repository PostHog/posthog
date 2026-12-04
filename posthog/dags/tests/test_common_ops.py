import os
import sys
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import pytest

from django.conf import settings
from django.test import override_settings

from dagster import build_op_context
from parameterized import parameterized

from posthog.dags.common import bounded_batches, run_in_processes
from posthog.dags.common.ops import get_all_team_ids_op
from posthog.test.waiting import wait_until


def _collect_batches(op_config: dict) -> list[list[int]]:
    return [output.value for output in get_all_team_ids_op(build_op_context(op_config=op_config))]


class TestGetAllTeamIdsOp:
    @parameterized.expand(
        [
            (
                "default_yields_all_batches",
                {"team_ids": [1, 2, 3, 4, 5], "batch_size": 2},
                [[1, 2], [3, 4], [5]],
            ),
            (
                "max_batches_truncates_to_first_n",
                {"team_ids": [1, 2, 3, 4, 5, 6, 7], "batch_size": 2, "max_batches": 2},
                [[1, 2], [3, 4]],
            ),
            (
                "max_batches_exceeding_total_yields_all",
                {"team_ids": [1, 2, 3], "batch_size": 1, "max_batches": 100},
                [[1], [2], [3]],
            ),
            (
                "max_batches_zero_means_unlimited",
                {"team_ids": [1, 2, 3, 4, 5], "batch_size": 1, "max_batches": 0},
                [[1], [2], [3], [4], [5]],
            ),
        ]
    )
    def test_batches(self, _name: str, op_config: dict, expected: list[list[int]]):
        assert _collect_batches(op_config) == expected

    def test_negative_max_batches_rejected(self):
        with pytest.raises(ValueError, match="max_batches must be >= 0"):
            _collect_batches({"team_ids": [1, 2, 3], "batch_size": 1, "max_batches": -1})


class TestBoundedBatches:
    @parameterized.expand(
        [
            ("empty_input_yields_no_batches", 0, 3, 2, []),
            ("input_below_min_batch_size_is_one_batch", 3, 3, 5, [[0, 1, 2]]),
            ("small_input_uses_min_batch_size", 7, 10, 2, [[0, 1], [2, 3], [4, 5], [6]]),
            ("large_input_grows_batches_to_stay_under_max", 10, 3, 1, [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9]]),
        ]
    )
    def test_splits_in_order_within_max_batches(
        self, _name: str, item_count: int, max_batches: int, min_batch_size: int, expected: list[list[int]]
    ) -> None:
        batches = bounded_batches(list(range(item_count)), max_batches=max_batches, min_batch_size=min_batch_size)

        assert batches == expected
        assert len(batches) <= max_batches

    @parameterized.expand([("zero_max_batches", 0, 1), ("zero_min_batch_size", 1, 0)])
    def test_rejects_non_positive_bounds(self, _name: str, max_batches: int, min_batch_size: int) -> None:
        with pytest.raises(ValueError):
            bounded_batches([1, 2], max_batches=max_batches, min_batch_size=min_batch_size)


def _square_with_pid(value: int) -> dict[str, int]:
    return {"square": value * value, "pid": os.getpid()}


def _touch_or_exit(path: str) -> None:
    if path.endswith("exit"):
        os._exit(1)
    Path(path).touch()


def _write_pid_or_wait_for_its_exit(pid_path: str) -> bool:
    if pid_path.endswith("first"):
        partial_path = Path(f"{pid_path}.partial")
        partial_path.write_text(str(os.getpid()))
        partial_path.replace(pid_path)
        return True
    first_pid_path = Path(pid_path).with_name("first")
    wait_until(
        lambda: _process_has_exited(first_pid_path),
        timeout=60,
        interval=0.1,
        message="the first item's process never exited",
    )
    return True


def _process_has_exited(pid_path: Path) -> bool:
    if not pid_path.exists():
        return False
    try:
        os.kill(int(pid_path.read_text()), 0)
    except ProcessLookupError:
        return True
    return False


class TestRunInProcesses:
    def test_runs_each_item_in_a_spawned_process_in_item_order(self) -> None:
        with override_settings(TEST=False):
            results = run_in_processes(_square_with_pid, [1, 2, 3])

        assert [result["square"] for result in results] == [1, 4, 9]
        assert os.getpid() not in {result["pid"] for result in results}

    def test_spawned_processes_import_the_code_when_it_is_not_on_sys_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        code_dir = Path(settings.BASE_DIR).resolve()
        monkeypatch.setattr(sys, "path", [path for path in sys.path if Path(path or ".").resolve() != code_dir])

        with override_settings(TEST=False):
            results = run_in_processes(_square_with_pid, [1, 2])

        assert [result["square"] for result in results] == [1, 4]

    def test_an_abrupt_exit_does_not_stop_the_other_items(self, tmp_path: Path) -> None:
        paths = [str(tmp_path / "first"), str(tmp_path / "exit"), str(tmp_path / "last")]

        with override_settings(TEST=False), pytest.raises(BrokenProcessPool):
            run_in_processes(_touch_or_exit, paths)

        assert (tmp_path / "first").exists()
        assert (tmp_path / "last").exists()

    def test_a_finished_item_frees_its_process_before_the_slowest_item_finishes(self, tmp_path: Path) -> None:
        with override_settings(TEST=False):
            results = run_in_processes(
                _write_pid_or_wait_for_its_exit, [str(tmp_path / "first"), str(tmp_path / "last")]
            )

        assert results == [True, True]
