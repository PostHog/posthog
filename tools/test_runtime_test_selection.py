from __future__ import annotations

import os
import sys
import gzip
import json
import argparse
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from _pytest.pathlib import visit
from parameterized import parameterized

from tools.runtime_test_map import FORMAT_VERSION, merge_command, read_record, write_record
from tools.runtime_test_map_plugin import REPO_ROOT, RuntimeTestMapRecorder
from tools.runtime_test_selection import (
    SUBPROCESS_TESTS,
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
        (
            "python source change runs subprocess tests",
            [ChangedPath("M", "posthog/api/views.py")],
            set(SUBPROCESS_TESTS),
        ),
        (
            "migration falls back to snob",
            [ChangedPath("A", "posthog/migrations/0999_add_field.py")],
            {"posthog/test/test_snob_pick.py", *SUBPROCESS_TESTS},
        ),
        (
            "migration named like a test falls back to snob",
            [ChangedPath("M", "posthog/clickhouse/migrations/0999_events_test.py")],
            {"posthog/test/test_snob_pick.py", *SUBPROCESS_TESTS},
        ),
        (
            "renamed subprocess test is not selected under its old path",
            [
                ChangedPath("M", "posthog/api/views.py"),
                ChangedPath("D", "posthog/hogql/test/test_no_django_imports.py"),
                ChangedPath("A", "posthog/hogql/test/test_django_free_imports.py"),
            ],
            {"posthog/hogql/test/test_django_free_imports.py", "posthog/api/test/test_event_definition_python.py"},
        ),
    ]
)
def test_selects_tests_for_changed_files(_name: str, changes: list[ChangedPath], expected: set[str] | None) -> None:
    selected = select(changes)
    assert (None if selected is None else set(selected)) == expected


REPORT_SOURCE = '''"""Reports."""
import os


def build():
    return 1


def unmapped():
    return 3


class Report:
    kind = "daily"

    def render(self):
        return 2
'''
PYTHON_RECORD = {
    "version": FORMAT_VERSION,
    "units": [
        "posthog/queries/report.py::build",
        "posthog/queries/report.py::Report.render",
        "posthog/queries/report.py::<module>",
        "posthog/queries/report.py::Report",
        "posthog/api/views.py::<module>",
        "posthog/queries/apps.py::build",
    ],
    "global": [2, 3],
    "test_files": {
        "posthog/test/test_build.py": [0, 5],
        "posthog/test/test_render.py": [1],
        "posthog/test/test_views.py": [4],
    },
}


@parameterized.expand(
    [
        ("changed function selects its runners", "return 1", "return 10", "reach", {"posthog/test/test_build.py"}),
        ("changed method selects its runners", "return 2", "return 20", "reach", {"posthog/test/test_render.py"}),
        (
            "changed decorator reaches importers",
            "def build():",
            "@functools.cache\ndef build():",
            "reach",
            {"posthog/test/test_build.py", "posthog/test/test_render.py", "posthog/test/test_views.py"},
        ),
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
        (
            "existing function the map has not seen falls back to snob",
            "return 3",
            "return 30",
            "reach",
            {"posthog/test/test_snob_pick.py"},
        ),
        (
            "method added to an existing class reaches importers",
            "    def render(self):",
            "    def summary(self):\n        return 5\n\n    def render(self):",
            "reach",
            {"posthog/test/test_build.py", "posthog/test/test_render.py", "posthog/test/test_views.py"},
        ),
        (
            "added function selects nothing on its own",
            "class Report:",
            "def added():\n    return 3\n\n\nclass Report:",
            "reach",
            set(),
        ),
        (
            "model class body change falls back to snob",
            'kind = "daily"',
            'kind = "hourly"',
            "reach",
            {"posthog/test/test_snob_pick.py"},
            "posthog/models/report.py",
        ),
        (
            "standalone models module class body change falls back to snob",
            'kind = "daily"',
            'kind = "hourly"',
            "reach",
            {"posthog/test/test_snob_pick.py"},
            "posthog/models.py",
        ),
        (
            "mapped function in an apps module also falls back to snob",
            "return 1",
            "return 10",
            "reach",
            {"posthog/test/test_build.py", "posthog/test/test_snob_pick.py"},
            "posthog/queries/apps.py",
        ),
        (
            "model module constant change stays on the map",
            "import os",
            "import os\nLIMIT = 5",
            "reach",
            set(),
            "posthog/models/report.py",
        ),
    ]
)
def test_selects_tests_for_python_changes(
    _name: str,
    old: str,
    new: str,
    global_policy: str,
    expected: set[str] | None,
    path: str = "posthog/queries/report.py",
) -> None:
    graph = ImportGraph([])
    graph.importers["posthog/queries/report.py"] = {"posthog/queries/__init__.py"}
    graph.importers["posthog/queries/__init__.py"] = {"posthog/api/views.py"}
    selector = RuntimeSelector(RuntimeTestMap(PYTHON_RECORD), graph, global_policy)
    selection = RuntimeSelection()
    selector.select_for_python_change(
        selection, FileChange.between(path, REPORT_SOURCE, REPORT_SOURCE.replace(old, new))
    )
    selected = hybrid_tests(selection, SNOB)
    assert (None if selected is None else set(selected)) == expected


class SourceAtMapCommit:
    def __init__(self, source: str | None) -> None:
        self.source = source

    def read(self, revision: str, path: str) -> str | None:
        return self.source if revision == "0123abcd" else None


@parameterized.expand(
    [
        ("function present at the map commit never ran", "0123abcd", REPORT_SOURCE, [], set(), "unexercised:"),
        (
            "function present at an incomplete map's commit runs the test files the map lacks",
            "0123abcd",
            REPORT_SOURCE,
            ["posthog/test/test_lost.py"],
            {"posthog/test/test_lost.py"},
            "unexercised:",
        ),
        (
            "map without its missing test files falls back to snob",
            "0123abcd",
            REPORT_SOURCE,
            None,
            {"posthog/test/test_snob_pick.py"},
            "unknown_unit:",
        ),
        (
            "function newer than the map commit falls back to snob",
            "0123abcd",
            REPORT_SOURCE.replace("def unmapped", "def other"),
            [],
            {"posthog/test/test_snob_pick.py"},
            "unknown_unit:",
        ),
        (
            "file missing at the map commit falls back to snob",
            "0123abcd",
            None,
            [],
            {"posthog/test/test_snob_pick.py"},
            "unknown_unit:",
        ),
        (
            "map commit missing locally falls back to snob",
            "4567cdef",
            REPORT_SOURCE,
            [],
            {"posthog/test/test_snob_pick.py"},
            "unknown_unit:",
        ),
    ]
)
def test_unmapped_function_checks_the_map_commit(
    _name: str,
    source_commit: str,
    source_at_map_commit: str | None,
    missing_test_files: list[str] | None,
    expected: set[str],
    reason: str,
) -> None:
    record = {**PYTHON_RECORD, "source_commit": source_commit}
    if missing_test_files is not None:
        record["missing_test_files"] = missing_test_files
    selector = RuntimeSelector(RuntimeTestMap(record), ImportGraph([]))
    selector.blobs = SourceAtMapCommit(source_at_map_commit)  # type: ignore[assignment]
    selection = RuntimeSelection()
    selector.select_for_python_change(
        selection,
        FileChange.between("posthog/queries/report.py", REPORT_SOURCE, REPORT_SOURCE.replace("return 3", "return 30")),
    )
    assert hybrid_tests(selection, SNOB) == frozenset(expected)
    assert selection.reasons == [f"{reason}posthog/queries/report.py::unmapped"]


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


@parameterized.expand(
    [
        (
            "python change without a fallback skips snob",
            [ChangedPath("M", "posthog/api/views.py")],
            None,
            set(SUBPROCESS_TESTS),
            [],
            False,
            {},
        ),
        (
            "migrations with snob use snob and count their reasons",
            [
                ChangedPath("A", "posthog/migrations/0999_add_field.py"),
                ChangedPath("A", "posthog/migrations/1000_add_index.py"),
            ],
            SNOB,
            {"posthog/test/test_snob_pick.py", *SUBPROCESS_TESTS},
            [],
            True,
            {"model_change": 2},
        ),
        (
            "migration without snob names the migration and the missing snob",
            [ChangedPath("A", "posthog/migrations/0999_add_field.py")],
            None,
            set(),
            ["model_change:posthog/migrations/0999_add_field.py", "snob:no_selection"],
            False,
            {"model_change": 1},
        ),
        (
            "migration with failed snob names the migration and the snob failure",
            [ChangedPath("A", "posthog/migrations/0999_add_field.py")],
            SnobSelection.from_output({"snob": {"status": "error"}}),
            set(),
            ["model_change:posthog/migrations/0999_add_field.py", "snob:snob_error"],
            False,
            {"model_change": 1},
        ),
    ]
)
def test_python_change_output_follows_fallback_reasons(
    _name: str,
    changes: list[ChangedPath],
    snob: SnobSelection | None,
    tests: set[str],
    full_run_reasons: list[str],
    used_snob: bool,
    reason_counts: dict[str, int],
) -> None:
    runtime = RuntimeSelector(RuntimeTestMap(RECORD), ImportGraph([])).select("base", "head", changes)
    output = selection_output(runtime, snob, Path("map.json.gz"))
    assert output["combined"] == {"tests": sorted(tests), "count": len(tests)}
    assert output["ast"] == {"full_run_reasons": full_run_reasons}
    assert output["runtime"]["used_snob"] is used_snob
    assert output["runtime"]["reason_counts"] == reason_counts


def merge(tmp_path: Path, records: list[dict[str, object]], timed_files: list[str], min_coverage: float = 0.95) -> Path:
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
            min_coverage=min_coverage,
            source_commit="0123abcd",
        )
    )
    return output


def test_merge_joins_records_on_unit_names(tmp_path: Path) -> None:
    first = {"version": FORMAT_VERSION, "units": ["a.py::f", "b.py::g"], "global": [1], "test_files": {"t1.py": [0]}}
    second = {"version": FORMAT_VERSION, "units": ["./b.py::g", "a.py::f"], "global": [], "test_files": {"t2.py": [1]}}
    merged = read_record(merge(tmp_path, [first, second], ["t1.py", "t2.py", "t3.py"], min_coverage=0.5))
    units = merged["units"]
    assert {test_file: {units[unit] for unit in ids} for test_file, ids in merged["test_files"].items()} == {
        "t1.py": {"a.py::f"},
        "t2.py": {"a.py::f"},
    }
    assert {units[unit] for unit in merged["global"]} == {"b.py::g"}
    test_map = RuntimeTestMap.load(tmp_path / "map.json.gz")
    assert test_map.source_commit == "0123abcd"
    assert test_map.missing_test_files == ["t3.py"]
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


def test_recorder_attributes_startup_code_to_global(tmp_path: Path) -> None:
    probe = REPO_ROOT / "startup_probe.py"
    (tmp_path / "startup_plugin.py").write_text(
        "def pytest_load_initial_conftests(early_config):\n"
        f"    exec(compile('def boot():\\n    pass\\nboot()', {str(probe)!r}, 'exec'), {{}})\n"
    )
    (tmp_path / "test_probe.py").write_text("def test_probe():\n    pass\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    env = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}
    env |= {
        "PYTHONPATH": os.pathsep.join([str(REPO_ROOT), str(tmp_path)]),
        "PYTEST_PLUGINS": "tools.runtime_test_map_plugin,startup_plugin",
        "RUNTIME_TEST_MAP_DIR": str(tmp_path / "out"),
    }
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:django", "-p", "no:cacheprovider", "test_probe.py"],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
    )
    [record_path] = (tmp_path / "out").iterdir()
    record = read_record(record_path)
    assert {record["units"][unit] for unit in record["global"]} == {
        "startup_probe.py::<module>",
        "startup_probe.py::boot",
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
