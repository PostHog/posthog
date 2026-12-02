from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from parameterized import parameterized

from tools.runtime_test_map import FORMAT_VERSION
from tools.runtime_test_map_plugin import RuntimeTestMapRecorder
from tools.runtime_test_selection import (
    ChangedPath,
    FileChange,
    ImportGraph,
    RuntimeSelection,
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


REPORT_SOURCE = '''"""Reports."""
import os


def build():
    return 1


class Report:
    kind = "daily"

    def render(self):
        return 2
'''
PYTHON_RECORD = {
    "version": FORMAT_VERSION,
    "units": [
        "posthog/models/report.py::build",
        "posthog/models/report.py::Report.render",
        "posthog/models/report.py::<module>",
        "posthog/models/report.py::Report",
        "posthog/api/views.py::<module>",
    ],
    "global": [2, 3],
    "test_files": {
        "posthog/test/test_build.py": [0],
        "posthog/test/test_render.py": [1],
        "posthog/test/test_views.py": [4],
    },
}


@parameterized.expand(
    [
        ("changed function selects its runners", "return 1", "return 10", "reach", {"posthog/test/test_build.py"}),
        ("changed method selects its runners", "return 2", "return 20", "reach", {"posthog/test/test_render.py"}),
        (
            "docstring and import edits select nothing",
            '"""Reports."""\nimport os',
            '"""Other."""\nimport sys',
            "reach",
            set(),
        ),
        (
            "class body change reaches re-exporter importers",
            'kind = "daily"',
            'kind = "hourly"',
            "reach",
            {"posthog/test/test_build.py", "posthog/test/test_render.py", "posthog/test/test_views.py"},
        ),
        ("global class body under the full policy runs everything", 'kind = "daily"', 'kind = "x"', "full", None),
    ]
)
def test_selects_tests_for_python_changes(
    _name: str, old: str, new: str, global_policy: str, expected: set[str] | None
) -> None:
    graph = ImportGraph([])
    graph.importers["posthog/models/report.py"] = {"posthog/models/__init__.py"}
    graph.importers["posthog/models/__init__.py"] = {"posthog/api/views.py"}
    selector = RuntimeSelector(RuntimeTestMap(PYTHON_RECORD), graph, global_policy)
    selection = RuntimeSelection()
    selector.select_for_python_change(
        selection, FileChange.between("posthog/models/report.py", REPORT_SOURCE, REPORT_SOURCE.replace(old, new))
    )
    selected = hybrid_tests(selection, SNOB)
    assert (None if selected is None else set(selected)) == expected


def test_recorder_maps_file_reads_and_listings_to_the_running_test(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "rows.csv").write_text("a,b\n")
    package_dir = tmp_path / "recorded_package"
    package_dir.mkdir()
    (package_dir / "__init__.py").write_text("")
    (package_dir / "child.py").write_text("")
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
