# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Writes PostMono's libs reach evidence: the units a change to a lib package reaches.

    uv run --no-project .github/scripts/lib_importers.py --base <sha> --head <sha> \\
        --graph hoglint-evidence.json --out lib-importers.json

It follows the lib cascade of .github/scripts/turbo-discover.js. A unit is reached when its Python imports the lib's
module, or when it depends on such a unit through the import graph in Hoglint's `watched` answer (format 2).
`django` is reached when core Python imports the module, or when a reached unit is not isolated, because core can
import that unit's internals.

Hoglint records no edge to a lib, because the lib installs as a distribution, so the import statements in the tree
are the only record of who uses it. The scan reads the checkout as it is, which must be --head.

A graph that is missing, malformed, incomplete, dirty or stamped for other revisions writes `complete: false`, which
PostMono widens. So does a deleted Python file under products/, because the graph describes the head tree and has no
edge left for that file's importers, and so does a Python source the scan cannot read, because it may be a consumer.
A failed git command exits nonzero and writes no file.
"""

import os
import re
import sys
import json
import argparse
import subprocess
from pathlib import Path
from typing import Any

# The repo files this producer reads besides the diff and the Python sources it scans. PostMono's producer registry
# reads this literal list by AST.
PRODUCER_INPUTS = []

# Each lib package directory, with the Python module it ships, as its package.json declares in pythonImportName.
# test_lib_importers.py pins this table to the package.json files.
LIB_PACKAGES = {
    "packages/owners-yaml": "owners_yaml",
    "packages/personhog-proto": "personhog",
}
PRODUCTS_DIR = "products"
# Roots that hold no product, so an importer there can only be answered with the full Django suite.
CORE_SCAN_DIRS = ("posthog", "ee", "common")
SKIPPED_SCAN_DIRS = {"__pycache__", "node_modules", ".venv"}
DJANGO = "django"
WATCHED_FORMAT = 2


def import_pattern(module: str) -> re.Pattern[str]:
    """Matches `import <module>` and `from <module> ...` at the start of a line, as turbo-discover.js does.

    The line anchor keeps mentions in comments and docstrings out, and the `.` or whitespace after the name stops
    owners_yaml from matching owners_yaml_extra. An import under `if TYPE_CHECKING:` still matches, which over-tests
    rather than missing a consumer.
    """
    return re.compile(rf"^[ \t]*(from|import)[ \t]+{re.escape(module)}([. \t]|$)", re.MULTILINE)


class GraphProblem(Exception):
    pass


class UnreadableSource(Exception):
    pass


class ImportGraph:
    """Hoglint's `watched` answer, format 2: one group per unit, named by the unit id, and each group's imports."""

    def __init__(self, imports: dict[str, set[str]], isolated: set[str]) -> None:
        self.imports = imports
        self.isolated = isolated

    @classmethod
    def read(cls, path: Path, base: str, head: str) -> "ImportGraph":
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            raise GraphProblem(f"{path} is missing")
        except (OSError, ValueError) as error:
            raise GraphProblem(f"{path} is unreadable: {error}")
        if not isinstance(data, dict) or data.get("format") != WATCHED_FORMAT:
            raise GraphProblem(f"{path} is not format {WATCHED_FORMAT}")
        if data.get("head") != head:
            raise GraphProblem(f"{path} describes head {data.get('head')!r}, not {head}")
        # Hoglint stamps base from 0.3.x on. Like PostMono's reader, a present stamp must match and a missing one passes.
        if data.get("base") is not None and data.get("base") != base:
            raise GraphProblem(f"{path} describes base {data.get('base')!r}, not {base}")
        if data.get("dirty") is not False:
            raise GraphProblem(f"{path} does not say its scanned files match its head")
        if data.get("complete") is not True:
            raise GraphProblem(f"{path} says it is incomplete")
        return cls(cls._imports(data.get("graph")), cls._isolated(data.get("groups")))

    @staticmethod
    def _imports(graph: Any) -> dict[str, set[str]]:
        if not isinstance(graph, dict):
            raise GraphProblem("graph is not an object")
        imports: dict[str, set[str]] = {}
        for group, imported in graph.items():
            if not isinstance(imported, list) or not all(isinstance(name, str) for name in imported):
                raise GraphProblem(f"graph.{group} is not a list of strings")
            imports[group] = set(imported)
        return imports

    @staticmethod
    def _isolated(groups: Any) -> set[str]:
        if not isinstance(groups, dict):
            raise GraphProblem("groups is not an object")
        isolated: set[str] = set()
        for group, entry in groups.items():
            if not isinstance(entry, dict):
                raise GraphProblem(f"group {group} is not an object")
            claimed = entry.get("claimed")
            if claimed is not None and not isinstance(claimed, str):
                raise GraphProblem(f"group {group} claimed is not a path or null")
            passes = entry.get("passes")
            if not isinstance(passes, bool):
                raise GraphProblem(f"group {group} passes is not true or false")
            if passes:
                isolated.add(group)
        return isolated

    def dependents(self, seeds: set[str]) -> set[str]:
        """Every group whose imports reach one of `seeds`, at any depth, less the seeds."""
        importers: dict[str, set[str]] = {}
        for group, imported in self.imports.items():
            for name in imported:
                importers.setdefault(name, set()).add(group)
        found: set[str] = set()
        queue = list(seeds)
        while queue:
            current = queue.pop()
            for importer in importers.get(current, set()):
                if importer not in found and importer not in seeds:
                    found.add(importer)
                    queue.append(importer)
        return found


class LibImporters:
    def __init__(self, root: Path, base: str, head: str) -> None:
        self.root = root
        self.base = base
        self.head = head

    def _git_diff(self, *options: str) -> list[str]:
        command = ["git", "diff", "--name-only", "--no-renames", "-z", *options, self.base, self.head]
        # Read as bytes: text mode would turn a carriage return in a path into a line feed.
        output = subprocess.run(command, cwd=self.root, capture_output=True, check=True).stdout.decode("utf-8")
        return [file for file in output.split("\0") if file]

    def changed_modules(self) -> list[str]:
        changed = self._git_diff()
        return sorted(
            {
                module
                for directory, module in LIB_PACKAGES.items()
                if any(f.startswith(f"{directory}/") for f in changed)
            }
        )

    def deleted_product_python(self) -> list[str]:
        deleted = self._git_diff("--diff-filter=D")
        return [file for file in deleted if file.startswith(f"{PRODUCTS_DIR}/") and file.endswith(".py")]

    def _python_files(self, directory: Path) -> list[Path]:
        files: list[Path] = []
        for current, directories, names in os.walk(directory):
            directories[:] = sorted(name for name in directories if name not in SKIPPED_SCAN_DIRS)
            files.extend(Path(current, name) for name in sorted(names) if name.endswith(".py"))
        return files

    def _imports(self, file: Path, pattern: re.Pattern[str]) -> bool:
        try:
            text = file.read_text(errors="replace")
        except OSError as error:
            raise UnreadableSource(f"cannot read {file}: {error}")
        return pattern.search(text) is not None

    def products_importing(self, module: str) -> set[str]:
        pattern = import_pattern(module)
        products_dir = self.root / PRODUCTS_DIR
        if not products_dir.is_dir():
            return set()
        return {
            product.name
            for product in products_dir.iterdir()
            if product.is_dir()
            and product.name not in SKIPPED_SCAN_DIRS
            and any(self._imports(file, pattern) for file in self._python_files(product))
        }

    def core_imports(self, module: str) -> bool:
        pattern = import_pattern(module)
        return any(
            self._imports(file, pattern)
            for directory in CORE_SCAN_DIRS
            for file in self._python_files(self.root / directory)
        )

    def products(self) -> set[str]:
        products_dir = self.root / PRODUCTS_DIR
        if not products_dir.is_dir():
            return set()
        return {
            entry.name for entry in products_dir.iterdir() if entry.is_dir() and entry.name not in SKIPPED_SCAN_DIRS
        }

    def evidence(self, graph_file: Path) -> dict[str, Any]:
        modules = self.changed_modules()
        if not modules:
            return {"format": 1, "complete": True, "targets": []}
        try:
            graph = ImportGraph.read(graph_file, self.base, self.head)
        except GraphProblem as problem:
            sys.stderr.write(f"lib_importers: {problem}; the libs reach is incomplete\n")
            return {"format": 1, "complete": False, "targets": []}
        importers: set[str] = set()
        django = False
        try:
            for module in modules:
                importers |= self.products_importing(module)
                django = django or self.core_imports(module)
        except UnreadableSource as problem:
            sys.stderr.write(f"lib_importers: {problem}; the libs reach is incomplete\n")
            return {"format": 1, "complete": False, "targets": []}
        reached = set(importers)
        if importers:
            deleted = self.deleted_product_python()
            if deleted:
                sys.stderr.write(f"lib_importers: deleted product files {deleted} have no importer edges\n")
                return {"format": 1, "complete": False, "targets": []}
            # The walk passes through every group, core ones too, but only product directories are units.
            reached |= graph.dependents(importers) & self.products()
            django = django or any(unit not in graph.isolated for unit in reached)
        if django:
            reached.add(DJANGO)
        return {"format": 1, "complete": True, "targets": sorted(reached)}


def stamped_writer(base: str, head: str) -> Any:
    # The envelope lives in PostMono's PostHog adapter, a standalone uv project whose module uses the standard
    # library only, so a path entry is enough to share it.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "postmono-posthog"))
    from postmono_posthog.evidence_file import StampedEvidenceWriter  # ty: ignore[unresolved-import]

    return StampedEvidenceWriter(base, head)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path("."), help="the checkout to scan, at --head")
    parser.add_argument("--base", required=True, help="the full SHA of the diff's base")
    parser.add_argument("--head", required=True, help="the full SHA of the checked-out head")
    parser.add_argument("--graph", type=Path, required=True, help="Hoglint's watched answer, format 2")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    # Built first, so a bad stamp fails before the scan and writes nothing.
    writer = stamped_writer(args.base, args.head)
    evidence = LibImporters(args.root, args.base, args.head).evidence(args.graph)
    writer.write(args.out, evidence)


if __name__ == "__main__":
    main()
