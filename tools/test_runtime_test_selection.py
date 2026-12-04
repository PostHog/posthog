from __future__ import annotations

import os
import sys
import gzip
import json
import argparse
from datetime import datetime
from pathlib import Path

import pytest

from _pytest.pathlib import visit
from parameterized import parameterized

from tools.runtime_test_map import FORMAT_VERSION, merge_command, read_record, write_record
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
    selection_output,
    stamped_selection_output,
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
        ("syntax error runs everything", "return 1", "return (", "reach", None),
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


@parameterized.expand(
    [
        ("snob selection adds its tests", SNOB, {"posthog/test/test_snob_pick.py"}, [], True),
        ("no snob selection runs everything", None, set(), ["snob:no_selection"], False),
        (
            "snob full run runs everything",
            SnobSelection("full", ("ast:conftest",), frozenset()),
            set(),
            ["snob:ast:conftest"],
            False,
        ),
        (
            "failed snob runs everything",
            SnobSelection.from_output({"snob": {"status": "error"}, "combined": {"tests": ["posthog/test/test_a.py"]}}),
            set(),
            ["snob:snob_error"],
            False,
        ),
    ]
)
def test_unread_file_output_follows_snob(
    _name: str, snob: SnobSelection | None, tests: set[str], full_run_reasons: list[str], used_snob: bool
) -> None:
    runtime = RuntimeSelection(unread_files=["posthog/queries/other.sql"])
    output = selection_output(runtime, snob, Path("map.json.gz"))
    assert output["combined"] == {"tests": sorted(tests), "count": len(tests)}
    assert output["ast"] == {"full_run_reasons": full_run_reasons}
    assert output["runtime"]["used_snob"] is used_snob


@pytest.mark.parametrize(
    "source_commit, recorded_at",
    [
        pytest.param("0123abcd", "2026-01-02T03:04:05Z", id="stamped map"),
        pytest.param(None, None, id="map from before the stamp"),
    ],
)
def test_selection_output_carries_the_map_source(
    tmp_path: Path, source_commit: str | None, recorded_at: str | None
) -> None:
    map_path = tmp_path / "map.json.gz"
    write_record(
        map_path,
        units=UNITS,
        global_units={1},
        units_by_test_file={"posthog/test/test_report.py": {0}},
        source_commit=source_commit,
        recorded_at=recorded_at,
    )
    assert ("source_commit" in read_record(map_path)) is (source_commit is not None)
    output = stamped_selection_output(RuntimeSelection(), None, map_path, RuntimeTestMap.load(map_path))
    assert output["runtime"]["map_source_commit"] == source_commit
    assert output["runtime"]["map_recorded_at"] == recorded_at


def merge(tmp_path: Path, records: list[dict[str, object]], timed_files: list[str]) -> Path:
    records_dir = tmp_path / "records"
    records_dir.mkdir()
    for index, record in enumerate(records):
        with gzip.open(records_dir / f"record-{index}.json.gz", "wt", encoding="utf-8") as handle:
            json.dump(record, handle)
    durations = tmp_path / ".test_durations"
    durations.write_text(json.dumps({f"{test_file}::test_a": 1.0 for test_file in timed_files}))
    output = tmp_path / "map.json.gz"
    merge_command(
        argparse.Namespace(
            input=str(records_dir),
            output=str(output),
            durations=str(durations),
            min_coverage=0.95,
            source_commit="0123abcd",
        )
    )
    return output


def test_merge_joins_records_on_unit_names(tmp_path: Path) -> None:
    first = {"version": FORMAT_VERSION, "units": ["a.py::f", "b.py::g"], "global": [1], "test_files": {"t1.py": [0]}}
    second = {"version": FORMAT_VERSION, "units": ["./b.py::g", "a.py::f"], "global": [], "test_files": {"t2.py": [1]}}
    merged = read_record(merge(tmp_path, [first, second], ["t1.py", "t2.py"]))
    units = merged["units"]
    assert {test_file: {units[unit] for unit in ids} for test_file, ids in merged["test_files"].items()} == {
        "t1.py": {"a.py::f"},
        "t2.py": {"a.py::f"},
    }
    assert {units[unit] for unit in merged["global"]} == {"b.py::g"}
    test_map = RuntimeTestMap.load(tmp_path / "map.json.gz")
    assert test_map.source_commit == "0123abcd"
    assert test_map.recorded_at is not None and datetime.strptime(test_map.recorded_at, "%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize(
    "versions, timed_files, error",
    [
        pytest.param([FORMAT_VERSION], ["t1.py", "t2.py"], SystemExit, id="records miss timed test files"),
        pytest.param([1, FORMAT_VERSION], ["t1.py"], ValueError, id="records mix format versions"),
    ],
)
def test_merge_refuses_bad_records(
    tmp_path: Path, versions: list[int], timed_files: list[str], error: type[BaseException]
) -> None:
    records: list[dict[str, object]] = [
        {"version": version, "units": ["a.py::f"], "global": [], "test_files": {"t1.py": [0]}} for version in versions
    ]
    with pytest.raises(error):
        merge(tmp_path, records, timed_files)


def test_recorder_maps_code_reads_and_listings_to_the_running_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "rows.csv").write_text("a,b\n")
    (data_dir / "other.csv").write_text("c,d\n")
    package_dir = tmp_path / "recorded_package"
    package_dir.mkdir()
    (package_dir / "__init__.py").write_text("")
    (package_dir / "child.py").write_text("")
    collected_dir = tmp_path / "collected"
    collected_dir.mkdir()
    removed_dir = tmp_path / "removed"
    removed_dir.mkdir()
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    recorder = RuntimeTestMapRecorder(tmp_path / "out")
    recorder.repo_prefix = f"{tmp_path}/"
    test_units: set[int] = set()
    assert recorder.start()
    try:
        recorder.record_into(test_units)
        (data_dir / "rows.csv").read_text()
        os.listdir(data_dir)
        __import__("recorded_package.child")
        list(visit(str(collected_dir), lambda entry: True))
        os.chdir(removed_dir)
        removed_dir.rmdir()
        (data_dir / "other.csv").read_text()
    finally:
        recorder.stop()
        for module in [name for name in sys.modules if name.startswith("recorded_package")]:
            del sys.modules[module]
    names = {name for name, unit_id in recorder.unit_ids.items() if unit_id in test_units}
    assert names == {
        "data/rows.csv::<read>",
        "data/other.csv::<read>",
        "data::<listdir>",
        "recorded_package/__init__.py::<module>",
        "recorded_package/child.py::<module>",
    }


def test_recorder_flush_failure_does_not_fail_the_session(tmp_path: Path, pytestconfig: pytest.Config) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("")
    recorder = RuntimeTestMapRecorder(blocked / "out")
    recorder.units_by_test_file["posthog/test/test_a.py"] = {recorder.unit_id("posthog/a.py::f")}
    recorder.pytest_unconfigure(pytestconfig)
    assert list(tmp_path.iterdir()) == [blocked]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
