from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from check_test_time import (
    PytestFunction,
    TimedTest,
    changed_test_functions,
    junit_cases,
    parse_test_functions,
    section,
    timed,
)

BASE_FILE = "class TestX:\n    def test_slow(self):\n        assert compute() == 1\n        assert compute() != 2\n"


def commit(repo: Path, files: dict[str, str | None]) -> str:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "c"], check=True
    )
    return subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


TWO_COPIES = "class TestA:\n    def test_slow(self):\n        assert first()\n\nclass TestB:\n    def test_slow(self):\n        assert second()\n"


@pytest.mark.parametrize(
    "head_files, expected_added, expected_removed",
    [
        ({"a/test_x.py": None, "b/test_x.py": BASE_FILE}, [], []),
        ({"a/test_x.py": BASE_FILE.replace("test_slow", "test_renamed").replace("!= 2", "!= 3")}, [], []),
        (
            {"a/test_x.py": BASE_FILE + "    def test_new(self):\n        assert other() is None\n"},
            ["TestX::test_new"],
            [],
        ),
        (
            {"a/test_x.py": "class TestX:\n    def test_other(self):\n        assert unrelated(1, 2, 3) == {}\n"},
            ["TestX::test_other"],
            ["TestX::test_slow"],
        ),
        ({"a/test_x.py": None, "b/test_y.py": TWO_COPIES}, ["TestB::test_slow"], []),
    ],
    ids=["move", "rename_with_edit", "addition", "replacement", "one_removed_explains_one_added"],
)
def test_counts_only_tests_that_are_new_or_gone(
    tmp_path: Path, head_files: dict[str, str | None], expected_added: list[str], expected_removed: list[str]
) -> None:
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    base = commit(tmp_path, {"a/test_x.py": BASE_FILE})
    head = commit(tmp_path, head_files)
    added, removed = changed_test_functions(str(tmp_path), base, head)
    assert [f.qualname for f in added] == expected_added
    assert [f.qualname for f in removed] == expected_removed


def report(*cases: tuple[str, str, float]) -> str:
    rows = "".join(f'<testcase classname="m.{c}" name="{n}" file="m.py" time="{t}"/>' for c, n, t in cases)
    return f"<testsuites><testsuite>{rows}</testsuite></testsuites>"


@pytest.mark.parametrize(
    "source, reports, qualname, expected",
    [
        (
            "class TestX:\n    def test_a(self): pass\n    def test_b(self): pass\n",
            {
                "junit-results-backend-core-1": [
                    ("TestX", "test_a_0_one", 15.0),
                    ("TestX", "test_a_1_two", 0.1),
                    ("TestX", "test_b", 0.3),
                ],
                "junit-results-backend-core-1-attempt2": [
                    ("TestX", "test_a_0_one", 15.0),
                    ("TestX", "test_a_1_two", 0.1),
                    ("TestX", "test_b", 0.3),
                ],
            },
            "TestX::test_a",
            (2, 0.3),
        ),
        (
            "class TestX:\n    def test_b(self): pass\n    def test_a(self): pass\n    def test_a_7_days(self): pass\n",
            {"junit-core": [("TestX", "test_b", 0.1), ("TestX", "test_a", 1.0), ("TestX", "test_a_7_days", 12.0)]},
            "TestX::test_a",
            (1, 1.0),
        ),
        (
            "class MixinX:\n    def test_a(self): pass\n\nclass TestY(MixinX):\n    def test_b(self): pass\n",
            {"junit-core": [("TestY", "test_b", 0.1), ("TestY", "test_a", 3.0), ("TestZ", "test_a", 3.0)]},
            "MixinX::test_a",
            (2, 6.0),
        ),
        (
            "def test_a(): pass\n\nclass TestX:\n    def test_a(self): pass\n",
            {"junit-core": [("m", "test_a", 0.1), ("TestX", "test_a", 12.0)]},
            "test_a",
            (1, 0.1),
        ),
    ],
    ids=["rerun_once_without_warm_up", "longer_sibling_name", "mixin_subclasses", "module_test_beside_method"],
)
def test_times_each_case_of_a_new_test_once(
    tmp_path: Path,
    source: str,
    reports: dict[str, list[tuple[str, str, float]]],
    qualname: str,
    expected: tuple[int, float],
) -> None:
    for leg, cases in reports.items():
        (tmp_path / leg).mkdir()
        (tmp_path / leg / "junit-core.xml").write_text(report(*cases))
    function = next(f for f in parse_test_functions(source, "m.py") if f.qualname == qualname)
    result = timed(function, junit_cases(tmp_path))
    assert result is not None
    assert (result.cases, round(result.seconds, 2)) == expected


@pytest.mark.parametrize("seconds, status", [(9.9, "ok"), (10.0, "warn")])
def test_warns_only_when_a_new_test_reaches_the_limit(seconds: float, status: str) -> None:
    slowest = TimedTest(PytestFunction("m.py", "TestX::test_a", ""), 3, seconds)
    assert section([slowest], removed=0, removed_seconds=0)["status"] == status


def test_a_path_from_the_pr_stays_inside_its_table_cell() -> None:
    slowest = TimedTest(PytestFunction("a`b|c.py", "test_a", ""), 1, 12.0)
    row = next(line for line in section([slowest], 0, 0)["body"].splitlines() if "test_a" in line)
    assert row == "| `a'b\\|c.py::test_a` | 1 | 12s |"
