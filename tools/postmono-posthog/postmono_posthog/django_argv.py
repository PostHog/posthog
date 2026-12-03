"""R3: what each Django variant collects, read from the marked argv arrays of the Django job.

The Django job runs every variant from its whole-tree targets less a list of ignored subtrees. A subtree ignored there
and targeted by no variant must run in another workflow, or its tests run nowhere. The policy names that workflow
(`run_elsewhere`), and this reader checks the named workflow really passes the subtree to pytest.
"""

import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from postmono_posthog.workflow import DiscoveryError, WorkflowText, is_content

MARKER = re.compile(r"^\s*# postmono: django\.([a-z_]+)\s*$")
ARRAY = re.compile(r"^\s*([A-Z_]+)=\((.*)\)\s*$")
IGNORES = "ignores"
IGNORE_FLAG = "--ignore="
# The compat variant's targets are a workflow env literal that the snob wrapper also reads.
COMPAT_VARIANT = "compat"
COMPAT_ENV = re.compile(r"^\s+CLICKHOUSE_COMPAT_PYTEST_TARGETS: '([^'$`]*)'\s*$")
UNSAFE = set("$`*?[{")


@dataclass(frozen=True)
class RunElsewhere:
    path: str
    # Repo path of the workflow file that runs the subtree, and the job inside it, if one is named.
    workflow: str
    job: str | None
    empty_ok: bool


@dataclass(frozen=True)
class DjangoArgv:
    targets: dict[str, tuple[str, ...]]
    ignored: tuple[str, ...]

    def targeted(self, path: str) -> bool:
        """Whether a variant names the subtree, or a path inside it, as a target. A target above it does not count:
        the ignores cancel it in the variants that share them."""
        return any(is_under(target, path) for targets in self.targets.values() for target in targets)

    def ignored_elsewhere(self) -> list[str]:
        """The ignored subtrees that no variant targets."""
        return sorted(path for path in self.ignored if not self.targeted(path))


def normal_path(token: str) -> str:
    return PurePosixPath(token).as_posix().removeprefix("./")


def is_under(path: str, target: str) -> bool:
    return path == target or path.startswith(f"{target}/")


def literal_tokens(text: str, where: str) -> list[str]:
    if UNSAFE & set(text):
        raise DiscoveryError(f"{where} is not a literal: {text!r}")
    try:
        return shlex.split(text)
    except ValueError as error:
        raise DiscoveryError(f"{where} does not split as shell words: {error}") from error


class DjangoArgvReader:
    def __init__(self, workflow: WorkflowText, job: str) -> None:
        self.workflow = workflow
        self.job = job

    def read(self, variants: list[str]) -> DjangoArgv:
        arrays = self._marked_arrays()
        expected = {*variants, IGNORES} - {COMPAT_VARIANT}
        if set(arrays) != expected:
            raise DiscoveryError(
                f"the {self.job} job marks {sorted(arrays)}, but the policy needs exactly {sorted(expected)}"
            )
        targets: dict[str, tuple[str, ...]] = {}
        for variant in variants:
            tokens = self._compat_targets() if variant == COMPAT_VARIANT else arrays[variant]
            targets[variant] = tuple(normal_path(token) for token in tokens if not token.startswith("-"))
            if not targets[variant]:
                raise DiscoveryError(f"the {self.job} job's {variant} array names no target")
        ignored: list[str] = []
        for token in arrays[IGNORES]:
            if not token.startswith(IGNORE_FLAG):
                raise DiscoveryError(f"the {self.job} job's {IGNORES} array holds {token!r}, which is no --ignore=")
            ignored.append(normal_path(token.removeprefix(IGNORE_FLAG)))
        return DjangoArgv(targets=targets, ignored=tuple(ignored))

    def _marked_arrays(self) -> dict[str, list[str]]:
        lines = self.workflow.job(self.job)
        arrays: dict[str, list[str]] = {}
        for index, line in enumerate(lines):
            match = MARKER.match(line)
            if match is None:
                continue
            name = match.group(1)
            if name in arrays:
                raise DiscoveryError(f"the {self.job} job marks django.{name} twice")
            following = [later for later in lines[index + 1 :] if is_content(later)]
            array = ARRAY.match(following[0]) if following else None
            if array is None:
                raise DiscoveryError(f"the django.{name} marker in {self.job} is not followed by a NAME=(...) array")
            arrays[name] = literal_tokens(array.group(2), f"the django.{name} array")
        return arrays

    def _compat_targets(self) -> list[str]:
        found = [match.group(1) for line in self.workflow.lines if (match := COMPAT_ENV.match(line))]
        if len(found) != 1:
            raise DiscoveryError(f"{self.workflow.path} sets CLICKHOUSE_COMPAT_PYTEST_TARGETS {len(found)} times")
        return literal_tokens(found[0], "CLICKHOUSE_COMPAT_PYTEST_TARGETS")


class RunElsewhereCheck:
    """Checks every subtree the Django job ignores and no variant targets against the policy's `run_elsewhere`."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def check(self, argv: DjangoArgv, entries: list[RunElsewhere]) -> None:
        named = {entry.path for entry in entries}
        elsewhere = set(argv.ignored_elsewhere())
        if named != elsewhere:
            raise DiscoveryError(
                f"the Django job leaves {sorted(elsewhere)} to other jobs, but run_elsewhere names {sorted(named)}"
            )
        for entry in entries:
            if not any(is_under(entry.path, target) for target in self._pytest_targets(entry)):
                raise DiscoveryError(f"{entry.workflow} never passes {entry.path} or a directory above it to pytest")

    def _pytest_targets(self, entry: RunElsewhere) -> list[str]:
        """Paths the named workflow (or job) passes to pytest: the operands of a `pytest` line, or of a literal array
        assignment, which such a workflow builds first and expands into its pytest line."""
        workflow = WorkflowText(self.root / entry.workflow)
        lines = workflow.job(entry.job) if entry.job else workflow.lines
        targets: list[str] = []
        for line in lines:
            stripped = line.strip()
            array = ARRAY.match(stripped)
            if array is not None:
                words = array.group(2)
            elif stripped.startswith("pytest "):
                words = stripped.removeprefix("pytest ").rstrip("\\")
            else:
                continue
            try:
                tokens = shlex.split(words)
            except ValueError:
                continue
            targets.extend(normal_path(token) for token in tokens if not token.startswith("-") and "$" not in token)
        return targets
