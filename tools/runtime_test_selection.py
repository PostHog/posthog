"""Select backend test files for a diff from a runtime test map.

The selector diffs each changed Python file by AST and finds the changed units:
top-level functions, methods, class bodies and module bodies.

- A changed function or method selects the test files that ran it.
- A changed class or module body selects the test files that ran any unit of that file,
  of the `__init__.py` files that re-export it, and of the files that import those.
- A changed function that ran at import time, or in a session fixture, also reaches those importers.
- A changed file that is not Python selects the test files that read it.
  An added or deleted file also selects the test files that listed its directory.
- A changed test file always runs.
- A changed config file, a file that matches one of snob's full-run patterns, a file that does not parse,
  or a file that is not Python and was read during collection requests a full run.
- A changed file that is not Python and that no test read falls back to snob's selection when one is given.
  So does a changed class body in a models module, a migration, a changed function in an `apps.py` module,
  and a function the map does not know that existed at the base revision but not at the map's commit,
  or whose map has no commit or no list of the timed test files it lacks.
- A function the map does not know that existed at the map's commit never ran in the recorded test files,
  so it selects only the timed test files the map lacks.
- A changed decorator or default value of an existing function runs at import, so it reaches importers.
- A change to Python source also runs the tests that spawn interpreters or read source, which the map cannot see.

Print the selection in the shape `tools/test_selection_verdict.py` reads:

    uv run --no-project --with numpy python -m tools.runtime_test_selection --map map.json.gz \\
        --base-ref origin/master --snob-selection selection.json > runtime-selection.json
"""

from __future__ import annotations

import os
import ast
import sys
import json
import argparse
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np

from tools.runtime_test_map import LISTDIR_UNIT, MODULE_UNIT, READ_UNIT, read_record, records_reads
from tools.snob_backend_test_selection_shadow import FULL_RUN_PATTERNS

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ROOTS = ("posthog", "ee", "products", "common", "dags")
IMPORT_ROOTS = ("", "common/")
BACKEND_CONFIG_FILES = frozenset({"pyproject.toml", "uv.lock", "pytest.ini", "manage.py", "conftest.py"})
FRONTEND_PATH_PARTS = ("/frontend/", "/mobile/", "/desktop/")
GIT_TIMEOUT_SECONDS = 600
ADDED_OR_DELETED = frozenset({"A", "D"})
SNOB_FALLBACK_REASONS = ("non_python:", "unknown_unit:", "model_change:", "app_config:")
SUBPROCESS_TESTS = (
    "posthog/hogql/test/test_no_django_imports.py",
    "posthog/api/test/test_event_definition_python.py",
)


def git(*args: str, cwd: Path = REPO_ROOT) -> str:
    # The repository's post-checkout hook runs `pnpm install` in a new worktree, which stalls scratch checkouts.
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
        timeout=GIT_TIMEOUT_SECONDS,
    ).stdout


class BlobReader:
    def __init__(self) -> None:
        self.process = subprocess.Popen(
            ["git", "cat-file", "--batch"], cwd=REPO_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )

    def read(self, revision: str, path: str) -> str | None:
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.write(f"{revision}:{path}\n".encode())
        self.process.stdin.flush()
        header = self.process.stdout.readline().decode().split()
        if len(header) != 3 or header[1] != "blob":
            return None
        content = self.process.stdout.read(int(header[2]))
        self.process.stdout.read(1)
        return content.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class ChangedPath:
    status: str
    path: str


def changed_paths(base: str, head: str) -> list[ChangedPath]:
    changes = []
    for line in git("diff", "--name-status", "--no-renames", base, head).splitlines():
        status, _, path = line.partition("\t")
        changes.append(ChangedPath(status[:1], path))
    return changes


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return path.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def full_run_pattern(path: str) -> str | None:
    return next((pattern for pattern in FULL_RUN_PATTERNS if pattern in path), None)


def is_migration(path: str) -> bool:
    return "migrations" in PurePosixPath(path).parts


def is_models_module(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return parts[-1] == "models.py" or "models" in parts[:-1]


def is_backend_path(path: str) -> bool:
    if path in BACKEND_CONFIG_FILES:
        return True
    return path.startswith(tuple(f"{root}/" for root in LOCAL_ROOTS)) and not any(
        part in f"/{path}" for part in FRONTEND_PATH_PARTS
    )


def is_type_checking_block(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If) or node.orelse:
        return False
    test = node.test
    name = test.id if isinstance(test, ast.Name) else test.attr if isinstance(test, ast.Attribute) else ""
    return name == "TYPE_CHECKING"


def is_inert_statement(node: ast.stmt, position: int) -> bool:
    if isinstance(node, ast.Import | ast.ImportFrom) or is_type_checking_block(node):
        return True
    is_docstring = (
        isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    )
    return position == 0 and is_docstring


@dataclass(frozen=True)
class SourceUnits:
    functions: dict[str, str]
    containers: dict[str, str]
    definitions: dict[str, str]

    @classmethod
    def parse(cls, source: str | None) -> SourceUnits | None:
        if source is None:
            return cls({}, {}, {})
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return None
        units = cls({}, {}, {})
        units.visit(tree.body, prefix="", key=MODULE_UNIT, header="")
        return units

    def visit(self, body: list[ast.stmt], *, prefix: str, key: str, header: str) -> None:
        residual = [header]
        for position, node in enumerate(body):
            if is_inert_statement(node, position):
                continue
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                self.functions[f"{prefix}{node.name}"] = ast.dump(node)
                self.definitions[f"{prefix}{node.name}"] = "\n".join(
                    ast.dump(expression)
                    for expression in [*node.decorator_list, *node.args.defaults, *node.args.kw_defaults]
                    if expression is not None
                )
            elif isinstance(node, ast.ClassDef):
                class_key = f"{prefix}{node.name}"
                class_header = ast.dump(
                    ast.ClassDef(
                        name=node.name,
                        bases=node.bases,
                        keywords=node.keywords,
                        body=[],
                        decorator_list=node.decorator_list,
                        type_params=node.type_params,
                    )
                )
                self.visit(node.body, prefix=f"{class_key}.", key=class_key, header=class_header)
            else:
                residual.append(ast.dump(node))
        self.containers[key] = "\n".join(residual)


@dataclass(frozen=True)
class FileChange:
    path: str
    changed_functions: frozenset[str]
    changed_containers: frozenset[str]
    unparsable: bool = False
    added_functions: frozenset[str] = frozenset()

    @classmethod
    def between(cls, path: str, before: str | None, after: str | None) -> FileChange:
        old, new = SourceUnits.parse(before), SourceUnits.parse(after)
        if old is None or new is None:
            return cls(path, frozenset(), frozenset(), unparsable=True)
        added_functions = frozenset(new.functions.keys() - old.functions.keys())
        classes_with_added_methods = {
            function.rpartition(".")[0] for function in added_functions if function.rpartition(".")[0] in old.containers
        }
        containers_with_changed_definitions = {
            function.rpartition(".")[0] or MODULE_UNIT
            for function in changed_keys(old.definitions, new.definitions)
            if function in old.definitions and function in new.definitions
        }
        return cls(
            path,
            frozenset(changed_keys(old.functions, new.functions)),
            frozenset(changed_keys(old.containers, new.containers))
            | classes_with_added_methods
            | containers_with_changed_definitions,
            added_functions=added_functions,
        )


def changed_keys(before: dict[str, str], after: dict[str, str]) -> Iterator[str]:
    for key in before.keys() | after.keys():
        if before.get(key) != after.get(key):
            yield key


class ImportGraph:
    def __init__(self, files: Iterable[str]) -> None:
        self.files = frozenset(files)
        self.importers: dict[str, set[str]] = defaultdict(set)

    @classmethod
    def build(cls, root: Path) -> ImportGraph:
        paths = sorted(git("ls-files", "--", *(f"{local_root}/*.py" for local_root in LOCAL_ROOTS)).splitlines())
        graph = cls(paths)
        with ProcessPoolExecutor() as pool:
            for path, imported in zip(paths, pool.map(imported_modules, [root / path for path in paths], chunksize=64)):
                for module in imported:
                    resolved = graph.resolve(module, path)
                    if resolved and resolved != path:
                        graph.importers[resolved].add(path)
        return graph

    def resolve(self, module: str, importer: str) -> str | None:
        if module.startswith("."):
            level = len(module) - len(module.lstrip("."))
            package = PurePosixPath(importer).parent
            for _ in range(level - 1):
                package = package.parent
            relative = module.lstrip(".")
            base = f"{package}/{relative.replace('.', '/')}" if relative else str(package)
            return self.first_existing([f"{base}.py", f"{base}/__init__.py"])
        dotted = module.replace(".", "/")
        return self.first_existing(
            [candidate for root in IMPORT_ROOTS for candidate in (f"{root}{dotted}.py", f"{root}{dotted}/__init__.py")]
        )

    def first_existing(self, candidates: list[str]) -> str | None:
        return next((candidate for candidate in candidates if candidate in self.files), None)

    def module_change_reach(self, path: str) -> set[str]:
        reexporters = {path}
        frontier = [path]
        while frontier:
            current = frontier.pop()
            for importer in self.importers.get(current, ()):
                if importer.endswith("__init__.py") and importer not in reexporters:
                    reexporters.add(importer)
                    frontier.append(importer)
        reach = set(reexporters)
        for reexporter in reexporters:
            reach.update(self.importers.get(reexporter, ()))
        return reach


def imported_modules(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError, OSError):
        return []
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            modules.append(base)
            separator = "" if base.endswith(".") or not base else "."
            modules.extend(f"{base}{separator}{alias.name}" for alias in node.names if alias.name != "*")
    return modules


class RuntimeTestMap:
    def __init__(self, record: dict[str, Any]) -> None:
        self.records_reads = records_reads(record)
        self.units: list[str] = record["units"]
        self.unit_ids = {unit: index for index, unit in enumerate(self.units)}
        self.test_files: list[str] = sorted(record["test_files"])
        self.global_unit_ids = frozenset(record["global"])
        self.source_commit: str | None = record.get("source_commit")
        self.missing_test_files: list[str] | None = record.get("missing_test_files")
        self.recorded_at: str | None = record.get("recorded_at")
        self.code_unit_ids_by_file: dict[str, list[int]] = defaultdict(list)
        for index, unit in enumerate(self.units):
            path, _, name = unit.partition("::")
            if name not in (READ_UNIT, LISTDIR_UNIT):
                self.code_unit_ids_by_file[path].append(index)
        pairs_unit: list[np.ndarray] = []
        pairs_test: list[np.ndarray] = []
        for test_index, test_file in enumerate(self.test_files):
            ids = np.asarray(record["test_files"][test_file], dtype=np.int32)
            pairs_unit.append(ids)
            pairs_test.append(np.full(len(ids), test_index, dtype=np.int32))
        units = np.concatenate(pairs_unit) if pairs_unit else np.empty(0, dtype=np.int32)
        tests = np.concatenate(pairs_test) if pairs_test else np.empty(0, dtype=np.int32)
        order = np.argsort(units, kind="stable")
        self.tests_sorted_by_unit = tests[order]
        self.unit_offsets = np.searchsorted(units[order], np.arange(len(self.units) + 1))

    @classmethod
    def load(cls, path: Path) -> RuntimeTestMap:
        return cls(read_record(path))

    def tests_for_units(self, unit_ids: Iterable[int]) -> set[str]:
        selected: set[int] = set()
        for unit_id in unit_ids:
            start, end = self.unit_offsets[unit_id], self.unit_offsets[unit_id + 1]
            selected.update(self.tests_sorted_by_unit[start:end].tolist())
        return {self.test_files[index] for index in selected}

    def unit_id(self, path: str, unit: str) -> int | None:
        return self.unit_ids.get(f"{path}::{unit}")


@dataclass
class RuntimeSelection:
    mode: str = "selected"
    reasons: list[str] = field(default_factory=list)
    tests: set[str] = field(default_factory=set)
    changed_functions: int = 0
    module_level_changes: list[str] = field(default_factory=list)
    import_time_functions: list[str] = field(default_factory=list)
    unmapped_changed_files: int = 0
    unread_files: list[str] = field(default_factory=list)

    @property
    def needs_full_run(self) -> bool:
        return any(reason.startswith(("global:", "config:", "unparsable:")) for reason in self.reasons)

    @property
    def needs_snob(self) -> bool:
        return bool(self.unread_files) or any(reason.startswith(SNOB_FALLBACK_REASONS) for reason in self.reasons)


class RuntimeSelector:
    def __init__(self, test_map: RuntimeTestMap, graph: ImportGraph, global_policy: str = "reach") -> None:
        self.test_map = test_map
        self.graph = graph
        self.global_policy = global_policy
        self.blobs = BlobReader()
        self.map_commit_functions: dict[str, dict[str, str]] = {}

    def select(self, base: str, head: str, changes: list[ChangedPath]) -> RuntimeSelection:
        selection = RuntimeSelection()
        changed_python_source = False
        deleted_paths = {change.path for change in changes if change.status == "D"}
        for change in changes:
            path = change.path
            pattern = full_run_pattern(path)
            if pattern is not None and not is_test_file(path):
                selection.reasons.append(f"config:{path} matches {pattern}")
                continue
            if not is_backend_path(path):
                continue
            if change.status in ADDED_OR_DELETED:
                self.select_directory_listers(selection, path)
            if is_test_file(path) and not is_migration(path):
                if change.status != "D":
                    selection.tests.add(path)
                continue
            if path in BACKEND_CONFIG_FILES or path.endswith("/conftest.py"):
                selection.reasons.append(f"config:{path}")
                continue
            if not path.endswith(".py"):
                self.select_readers(selection, path)
                continue
            before, after = self.blobs.read(base, path), self.blobs.read(head, path)
            self.select_for_python_change(selection, FileChange.between(path, before, after))
            changed_python_source = True
        if changed_python_source:
            selection.tests.update(test for test in SUBPROCESS_TESTS if test not in deleted_paths)
        if selection.reasons:
            selection.mode = "fallback"
        return selection

    def select_units(self, selection: RuntimeSelection, unit_id: int, label: str) -> None:
        selection.tests |= self.test_map.tests_for_units([unit_id])
        if unit_id in self.test_map.global_unit_ids:
            selection.reasons.append(f"global:{label}")

    def select_directory_listers(self, selection: RuntimeSelection, path: str) -> None:
        directory = str(PurePosixPath(path).parent)
        unit_id = self.test_map.unit_id(directory, LISTDIR_UNIT)
        if unit_id is not None:
            self.select_units(selection, unit_id, f"{directory}::{LISTDIR_UNIT}")

    def select_readers(self, selection: RuntimeSelection, path: str) -> None:
        if not self.test_map.records_reads:
            selection.reasons.append(f"non_python:{path}")
            return
        unit_id = self.test_map.unit_id(path, READ_UNIT)
        if unit_id is None:
            selection.unread_files.append(path)
            return
        self.select_units(selection, unit_id, f"{path}::{READ_UNIT}")

    def functions_at_map_commit(self, path: str) -> dict[str, str]:
        if self.test_map.source_commit is None or self.test_map.missing_test_files is None:
            return {}
        if path not in self.map_commit_functions:
            units = SourceUnits.parse(self.blobs.read(self.test_map.source_commit, path))
            self.map_commit_functions[path] = units.functions if units else {}
        return self.map_commit_functions[path]

    def select_for_python_change(self, selection: RuntimeSelection, change: FileChange) -> None:
        if change.unparsable:
            selection.reasons.append(f"unparsable:{change.path}")
            return
        if change.path not in self.test_map.code_unit_ids_by_file:
            selection.unmapped_changed_files += 1
        if is_migration(change.path):
            selection.reasons.append(f"model_change:{change.path}")
        elif is_models_module(change.path):
            selection.reasons.extend(
                f"model_change:{change.path}::{container}"
                for container in sorted(change.changed_containers)
                if container != MODULE_UNIT
            )
        if PurePosixPath(change.path).name == "apps.py":
            selection.reasons.extend(
                f"app_config:{change.path}::{function}" for function in sorted(change.changed_functions)
            )
        for function in sorted(change.changed_functions):
            unit_id = self.test_map.unit_id(change.path, function)
            if unit_id is None:
                if function in change.added_functions:
                    continue
                if function in self.functions_at_map_commit(change.path):
                    selection.reasons.append(f"unexercised:{change.path}::{function}")
                    selection.tests.update(self.test_map.missing_test_files or ())
                else:
                    selection.reasons.append(f"unknown_unit:{change.path}::{function}")
                continue
            selection.changed_functions += 1
            selection.tests |= self.test_map.tests_for_units([unit_id])
            if unit_id in self.test_map.global_unit_ids:
                if self.global_policy == "full":
                    selection.reasons.append(f"global:{change.path}::{function}")
                    continue
                selection.import_time_functions.append(f"{change.path}::{function}")
        reaches_importers = bool(change.changed_containers) or any(
            unit.startswith(f"{change.path}::") for unit in selection.import_time_functions
        )
        if self.global_policy == "full":
            for container in sorted(change.changed_containers):
                if self.test_map.unit_id(change.path, container) in self.test_map.global_unit_ids:
                    selection.reasons.append(f"global:{change.path}::{container}")
        if change.changed_containers:
            selection.module_level_changes.extend(
                f"{change.path}::{container}" for container in sorted(change.changed_containers)
            )
        if reaches_importers:
            for reached in self.graph.module_change_reach(change.path):
                selection.tests |= self.test_map.tests_for_units(self.test_map.code_unit_ids_by_file.get(reached, ()))
                if is_test_file(reached):
                    selection.tests.add(reached)


@dataclass(frozen=True)
class SnobSelection:
    mode: str
    reasons: tuple[str, ...]
    tests: frozenset[str]

    @classmethod
    def from_output(cls, output: dict[str, Any]) -> SnobSelection:
        reasons = tuple(output.get("ast", {}).get("full_run_reasons") or ())
        if output.get("snob", {}).get("status") != "ok":
            reasons = (*reasons, "snob_error")
        tests = frozenset(output.get("combined", {}).get("tests") or ())
        return cls("full" if reasons else "selected", reasons, tests)


def hybrid_tests(runtime: RuntimeSelection, snob: SnobSelection | None) -> frozenset[str] | None:
    """The test files to run, or None for a full run.

    A change the runtime map cannot see falls back to snob.
    """
    if runtime.needs_full_run:
        return None
    if not runtime.needs_snob:
        return frozenset(runtime.tests)
    if snob is None or snob.mode != "selected":
        return None
    return frozenset(runtime.tests) | snob.tests


def selection_output(runtime: RuntimeSelection, snob: SnobSelection | None, map_path: Path) -> dict[str, Any]:
    tests = hybrid_tests(runtime, snob)
    full_run_reasons = list(runtime.reasons) if tests is None else []
    if tests is None and not runtime.needs_full_run:
        full_run_reasons += [f"snob:{reason}" for reason in (snob.reasons if snob else ("no_selection",))]
    return {
        "combined": {"tests": sorted(tests or ()), "count": len(tests or ())},
        "ast": {"full_run_reasons": full_run_reasons},
        "runtime": {
            "map": str(map_path),
            "tests": sorted(runtime.tests),
            "reasons": runtime.reasons,
            "reason_counts": dict(Counter(reason.partition(":")[0] for reason in runtime.reasons)),
            "changed_functions": runtime.changed_functions,
            "module_level_changes": runtime.module_level_changes,
            "import_time_functions": runtime.import_time_functions,
            "unmapped_changed_files": runtime.unmapped_changed_files,
            "unread_files": runtime.unread_files,
            "used_snob": tests is not None and runtime.needs_snob,
        },
    }


def stamped_selection_output(
    runtime: RuntimeSelection, snob: SnobSelection | None, map_path: Path, test_map: RuntimeTestMap
) -> dict[str, Any]:
    output = selection_output(runtime, snob, map_path)
    output["runtime"] |= {"map_source_commit": test_map.source_commit, "map_recorded_at": test_map.recorded_at}
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--map", required=True, help="Merged runtime map from tools/runtime_test_map.py merge")
    parser.add_argument("--base-ref", required=True, help="Revision to diff against")
    parser.add_argument("--head-ref", default="HEAD", help="Revision to select for")
    parser.add_argument("--snob-selection", help="snob's selection JSON, used for files that no test read")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print the JSON output")
    args = parser.parse_args()

    os.chdir(REPO_ROOT)
    map_path = Path(args.map)
    test_map = RuntimeTestMap.load(map_path)
    selector = RuntimeSelector(test_map, ImportGraph.build(REPO_ROOT))
    runtime = selector.select(args.base_ref, args.head_ref, changed_paths(args.base_ref, args.head_ref))
    snob = None
    if args.snob_selection and Path(args.snob_selection).is_file():
        snob = SnobSelection.from_output(json.loads(Path(args.snob_selection).read_text()))
    output = stamped_selection_output(runtime, snob, map_path, test_map)
    sys.stdout.write(json.dumps(output, indent=2 if args.pretty else None, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
