from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from _pytest.pathlib import visit
from parameterized import parameterized

from tools.runtime_test_map import FORMAT_VERSION
from tools.runtime_test_map_plugin import RuntimeTestMapRecorder
from tools.runtime_test_selection import (
    ChangedPath,
    ImportGraph,
    RuntimeSelector,
    RuntimeTestMap,
    SnobSelection,
    hybrid_tests,
)

UNITS = [
    "posthog/queries/report.sql::<read>",
    "posthog/settings/flags.yaml::<read>",
    "posthog/fixtures::<listdir>",
]
RECORD = {
    "version": FORMAT_VERSION,
    "units": UNITS,
    "global": [1],
    "test_files": {
        "posthog/test/test_report.py": [0],
        "posthog/test/test_fixtures.py": [2],
        "posthog/test/test_settings.py": [1],
    },
}
SNOB = SnobSelection("selected", (), frozenset({"posthog/test/test_snob_pick.py"}))


def select(changes: list[ChangedPath]) -> frozenset[str] | None:
    selector = RuntimeSelector(RuntimeTestMap(RECORD), ImportGraph([]))
    return hybrid_tests(selector.select("base", "head", changes), SNOB)


@parameterized.expand(
    [
        (
            "read file selects its readers",
            [ChangedPath("M", "posthog/queries/report.sql")],
            {"posthog/test/test_report.py"},
        ),
        (
            "unread file falls back to snob",
            [ChangedPath("M", "posthog/queries/other.sql")],
            {"posthog/test/test_snob_pick.py"},
        ),
        ("file read at collection runs everything", [ChangedPath("M", "posthog/settings/flags.yaml")], None),
        ("ClickHouse version change runs everything", [ChangedPath("M", ".github/clickhouse-versions.json")], None),
        (
            "added file selects directory listers",
            [ChangedPath("A", "posthog/fixtures/new.json")],
            {"posthog/test/test_fixtures.py", "posthog/test/test_snob_pick.py"},
        ),
        ("deleted test file is not selected", [ChangedPath("D", "posthog/test/test_gone.py")], set()),
        ("frontend file selects nothing", [ChangedPath("M", "frontend/src/app.tsx")], set()),
    ]
)
def test_selects_tests_for_changed_files(_name: str, changes: list[ChangedPath], expected: set[str] | None) -> None:
    selected = select(changes)
    assert (None if selected is None else set(selected)) == expected


def test_recorder_maps_file_reads_and_listings_to_the_running_test(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "rows.csv").write_text("a,b\n")
    package_dir = tmp_path / "recorded_package"
    package_dir.mkdir()
    (package_dir / "__init__.py").write_text("")
    (package_dir / "child.py").write_text("")
    collected_dir = tmp_path / "collected"
    collected_dir.mkdir()
    sys.path.insert(0, str(tmp_path))
    recorder = RuntimeTestMapRecorder(tmp_path / "out")
    recorder.repo_prefix = f"{tmp_path}/"
    test_units: set[int] = set()
    recorder.start()
    try:
        recorder.record_into(test_units)
        (data_dir / "rows.csv").read_text()
        os.listdir(data_dir)
        __import__("recorded_package.child")
        list(visit(str(collected_dir), lambda entry: True))
    finally:
        recorder.stop()
        sys.path.remove(str(tmp_path))
    names = {
        name
        for name, unit_id in recorder.unit_ids.items()
        if unit_id in test_units and name.endswith(("::<read>", "::<listdir>"))
    }
    assert names == {"data/rows.csv::<read>", "data::<listdir>"}


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
