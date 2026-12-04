"""R5: which units hold no test module, so a runner gives them no job.

A product run collects its whole folder less the subtrees `products/conftest.py` skips, so a test file there never
runs in the unit's job. This reader takes that list from the conftest itself, so the two cannot drift.
"""

import ast
import subprocess
from pathlib import Path, PurePosixPath

from postmono_posthog.workflow import DiscoveryError

CONFTEST = "conftest.py"
SKIPPED_NAME = "_SUBTREES_RUN_ELSEWHERE"
# The conftest also skips every top-level `<unit>/dags`, which it finds with a glob rather than a list.
SKIPPED_TOP_LEVEL = "dags"
TEST_DIRECTORIES = ("test", "tests")


class SkippedSubtreesReader:
    """Reads the literal tuple of subtrees the unit parent's conftest.py skips."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def read(self, parent: str) -> tuple[str, ...]:
        path = self.root / parent / CONFTEST
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError) as error:
            raise DiscoveryError(f"cannot read {parent}/{CONFTEST}: {error}") from error
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == SKIPPED_NAME for target in node.targets
            ):
                try:
                    value = ast.literal_eval(node.value)
                except ValueError as error:
                    raise DiscoveryError(f"{parent}/{CONFTEST} {SKIPPED_NAME} is not a literal") from error
                if not isinstance(value, tuple) or not all(isinstance(item, str) and item for item in value):
                    raise DiscoveryError(f"{parent}/{CONFTEST} {SKIPPED_NAME} is not a tuple of paths")
                return value
        raise DiscoveryError(f"{parent}/{CONFTEST} sets no {SKIPPED_NAME}")


class UnitTestFileCheck:
    def __init__(self, root: Path, python_files: tuple[str, ...]) -> None:
        self.root = root
        self.python_files = python_files

    def testless(self, parent: str) -> list[str]:
        skipped = SkippedSubtreesReader(self.root).read(parent)
        files_by_unit: dict[str, list[PurePosixPath]] = {}
        for path in self._tracked(parent):
            relative = PurePosixPath(path).relative_to(parent)
            if len(relative.parts) < 2:
                continue
            files_by_unit.setdefault(relative.parts[0], []).append(relative)
        testless: list[str] = []
        for unit, files in sorted(files_by_unit.items()):
            collected = [file for file in files if not self._skipped(file, skipped)]
            if any(self._is_test(file) for file in collected):
                continue
            # A new naming layout would read as testless and drop the unit's job, so refuse it.
            if any(file.suffix == ".py" and set(file.parts[1:-1]) & set(TEST_DIRECTORIES) for file in collected):
                raise DiscoveryError(f"{parent}/{unit} has Python under a test directory but no test module")
            testless.append(unit)
        return testless

    def _is_test(self, file: PurePosixPath) -> bool:
        return any(PurePosixPath(file.name).full_match(pattern) for pattern in self.python_files)

    def _skipped(self, file: PurePosixPath, skipped: tuple[str, ...]) -> bool:
        path = file.as_posix()
        if len(file.parts) > 2 and file.parts[1] == SKIPPED_TOP_LEVEL:
            return True
        return any(path == subtree or path.startswith(f"{subtree}/") for subtree in skipped)

    def _tracked(self, parent: str) -> list[str]:
        command = ["git", "ls-files", "-z", "--", f"{parent}/"]
        try:
            # Read as bytes: text mode would turn a carriage return in a path into a line feed.
            output = subprocess.run(command, cwd=self.root, capture_output=True, check=True).stdout.decode("utf-8")
        except (OSError, subprocess.CalledProcessError) as error:
            raise DiscoveryError(f"cannot list {parent}/: {error}") from error
        return [path for path in output.split("\0") if path]
