"""Pytest plugin that records which repository functions and files each test file uses.

Load it with `-p tools.runtime_test_map_plugin` or PYTEST_PLUGINS, and set RUNTIME_TEST_MAP_DIR.
Each pytest process writes one gzipped record into that directory; `tools/runtime_test_map.py merge` joins them.

Functions are seen through `sys.monitoring` PY_START events, disabled after the first call
and re-armed for every test. Files and directory listings are seen through the `open`,
`os.listdir` and `os.scandir` audit events. Reads done by subprocesses are not seen.

Recording starts before pytest-django runs `django.setup()`, so code that runs at startup is recorded as global.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Generator
from pathlib import Path
from types import CodeType
from typing import TYPE_CHECKING

import pytest

from tools.runtime_test_map import LISTDIR_UNIT, MODULE_UNIT, READ_UNIT, write_record

if TYPE_CHECKING:
    from _pytest.fixtures import FixtureDef, SubRequest

REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR_ENV = "RUNTIME_TEST_MAP_DIR"
GLOBAL_FIXTURE_SCOPES = frozenset({"session", "package"})
EXCLUDED_PATH_PARTS = (
    "/.venv/",
    "/site-packages/",
    "/node_modules/",
    "/.flox/",
    "/__pycache__/",
    "/.git/",
    "/.hypothesis/",
    "/.pytest_cache/",
    "/pytest-cache-files-",
)
PYTHON_SUFFIXES = (".py", ".pyc")
LISTING_EVENTS = frozenset({"os.listdir", "os.scandir"})
IMPORT_MACHINERY = "<frozen importlib._bootstrap_external>"
COLLECTION_PATH_PARTS = ("/_pytest/", "/pluggy/")
CANDIDATE_TOOL_IDS = (4, 3, 5)
UNRESOLVED = -1


def unit_name(qualname: str) -> str:
    outer = qualname.split(".<locals>", 1)[0].removesuffix("__annotate__").removesuffix(".")
    return MODULE_UNIT if not outer or outer.startswith("<") else outer


class RuntimeTestMapRecorder:
    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir
        self.repo_prefix = f"{REPO_ROOT}/"
        self.own_files = {os.path.normpath(__file__), str(REPO_ROOT / "tools" / "runtime_test_map.py")}
        self.unit_ids: dict[str, int] = {}
        self.code_units: dict[tuple[str, str], int | None] = {}
        self.path_units: dict[tuple[str, str], int | None] = {}
        self.global_units: set[int] = set()
        self.units_by_test_file: dict[str, set[int]] = {}
        self.target: set[int] = self.global_units
        self.tool_id: int | None = None
        self.active = False
        self.dropped_events = 0

    def start(self) -> bool:
        monitoring = sys.monitoring
        self.tool_id = next((tool for tool in CANDIDATE_TOOL_IDS if monitoring.get_tool(tool) is None), None)
        if self.tool_id is None:
            return False
        monitoring.use_tool_id(self.tool_id, "runtime_test_map")
        monitoring.register_callback(self.tool_id, monitoring.events.PY_START, self.on_py_start)
        monitoring.set_events(self.tool_id, monitoring.events.PY_START)
        self.active = True
        # An audit hook cannot be removed, so on_audit checks `active` instead.
        sys.addaudithook(self.on_audit)
        return True

    def stop(self) -> None:
        self.active = False
        if self.tool_id is None:
            return
        sys.monitoring.set_events(self.tool_id, sys.monitoring.events.NO_EVENTS)
        sys.monitoring.register_callback(self.tool_id, sys.monitoring.events.PY_START, None)
        sys.monitoring.free_tool_id(self.tool_id)
        self.tool_id = None

    def on_py_start(self, code: CodeType, instruction_offset: int) -> object:
        key = (code.co_filename, code.co_qualname)
        unit = self.code_units.get(key, UNRESOLVED)
        if unit == UNRESOLVED:
            unit = self.resolve_code(code)
            self.code_units[key] = unit
        if unit is not None:
            self.target.add(unit)
        return sys.monitoring.DISABLE

    def on_audit(self, event: str, args: tuple[object, ...]) -> None:
        if not self.active or (event != "open" and event not in LISTING_EVENTS):
            return
        try:
            self.record_audit(event, args, sys._getframe(1).f_code.co_filename)
        except Exception:
            self.dropped_events += 1

    def record_audit(self, event: str, args: tuple[object, ...], caller: str) -> None:
        kind = READ_UNIT
        if event in LISTING_EVENTS:
            # The import system and pytest's collection list every directory they search; only listings
            # by the code under test count, or every added file would request a full run.
            if caller == IMPORT_MACHINERY or any(part in caller for part in COLLECTION_PATH_PARTS):
                return
            kind = LISTDIR_UNIT
        raw = args[0] if args else None
        if raw is None or isinstance(raw, int):
            return
        path = os.fsdecode(raw)  # type: ignore[arg-type]
        key = (path, kind)
        unit = self.path_units.get(key, UNRESOLVED)
        if unit == UNRESOLVED:
            unit = self.resolve_path(path, kind)
            if os.path.isabs(path):
                self.path_units[key] = unit
        if unit is not None:
            self.target.add(unit)

    def resolve_code(self, code: CodeType) -> int | None:
        filename = os.path.normpath(code.co_filename)
        if not self.is_repository_path(filename) or filename in self.own_files:
            return None
        return self.unit_id(f"{filename[len(self.repo_prefix) :]}::{unit_name(code.co_qualname)}")

    def resolve_path(self, path: str, kind: str) -> int | None:
        filename = os.path.normpath(path if os.path.isabs(path) else os.path.join(os.getcwd(), path))
        if not self.is_repository_path(filename) or (kind == READ_UNIT and filename.endswith(PYTHON_SUFFIXES)):
            return None
        return self.unit_id(f"{filename[len(self.repo_prefix) :]}::{kind}")

    def is_repository_path(self, filename: str) -> bool:
        return filename.startswith(self.repo_prefix) and not any(part in filename for part in EXCLUDED_PATH_PARTS)

    def unit_id(self, key: str) -> int:
        return self.unit_ids.setdefault(key, len(self.unit_ids))

    def record_into(self, target: set[int]) -> None:
        self.target = target
        sys.monitoring.restart_events()

    def test_file_key(self, item: pytest.Item) -> str:
        path = Path(item.path).resolve()
        if path.is_relative_to(REPO_ROOT):
            return str(path.relative_to(REPO_ROOT))
        return item.nodeid.split("::", 1)[0]

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(
        self, item: pytest.Item, nextitem: pytest.Item | None
    ) -> Generator[None, object, object]:
        self.record_into(self.units_by_test_file.setdefault(self.test_file_key(item), set()))
        try:
            return (yield)
        finally:
            self.target = self.global_units

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_teardown(
        self, item: pytest.Item, nextitem: pytest.Item | None
    ) -> Generator[None, object, object]:
        if nextitem is None:
            self.record_into(self.global_units)
        return (yield)

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(
        self, fixturedef: FixtureDef[object], request: SubRequest
    ) -> Generator[None, object, object]:
        if fixturedef.scope not in GLOBAL_FIXTURE_SCOPES:
            return (yield)
        previous = self.target
        self.record_into(self.global_units)
        try:
            return (yield)
        finally:
            self.record_into(previous)

    def pytest_unconfigure(self, config: pytest.Config) -> None:
        self.stop()
        if not self.units_by_test_file:
            return
        path = self.output_dir / f"record-{os.getpid()}-{uuid.uuid4().hex[:8]}.json.gz"
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            write_record(
                path,
                units=sorted(self.unit_ids, key=self.unit_ids.__getitem__),
                global_units=self.global_units,
                units_by_test_file=self.units_by_test_file,
            )
        except Exception as error:
            sys.stderr.write(f"runtime test map: could not write {path}: {error}\n")
        if self.dropped_events:
            sys.stderr.write(f"runtime test map: dropped {self.dropped_events} file events that raised\n")


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    output_dir = os.environ.get(OUTPUT_DIR_ENV)
    if not output_dir:
        return
    recorder = RuntimeTestMapRecorder(Path(output_dir).resolve())
    if not recorder.start():
        sys.stderr.write("runtime test map: no free sys.monitoring tool id, so this process records nothing\n")
        return
    early_config.pluginmanager.register(recorder, "runtime_test_map_recorder")
