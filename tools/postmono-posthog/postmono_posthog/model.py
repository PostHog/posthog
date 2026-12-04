"""Builds PostMono's model: the decisions in postmono.toml plus every list the repo itself tells.

The model has the tables of a full policy file, so `postmono pick --model` reads it through the core's own checks. A
reader that cannot read its source raises DiscoveryError, and no model is written: a partial list would narrow.
"""

import copy
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from postmono_posthog.django_argv import DjangoArgvReader, RunElsewhere, RunElsewhereCheck
from postmono_posthog.django_matrix import DjangoMatrixCheck
from postmono_posthog.hoglint_config import HoglintConfigReader
from postmono_posthog.paths_filter import FilterGroup, PathsFilterReader
from postmono_posthog.producer_registry import ProducerRegistry
from postmono_posthog.pytest_config import PytestConfigReader
from postmono_posthog.unit_tests import UnitTestFileCheck
from postmono_posthog.unit_tree import UnitTreeReader
from postmono_posthog.workflow import DiscoveryError, WorkflowText

POLICY = "postmono.toml"
WORKFLOW = ".depot/workflows/ci-backend.yml"
FILTER_JOB = "changes"
FILTER_STEP = "filter"
MATRIX_JOB = "build_django_matrix"
PLAN_JOB = "turbo-discover"
DJANGO_JOB = "django"
BACKEND_FILTER = "backend"
# Files the backend tests read at runtime, which the backend filter's Markdown excludes would veto.
RUNTIME_FILTERS = ("product_prompts_read_at_runtime", "product_skills_read_at_runtime", "core_markdown_read_at_runtime")
SCHEMA_FILTER = "schema"
SCHEMA_EVIDENCE = "schema"
DJANGO_SUITE = "django"
# PostMono's own policy and adapter: a change to them never judges itself. The planner itself changes only through
# its pin in pyproject.toml and uv.lock, which postmono.toml's [run_all] lists.
SELF_PATHS = ("postmono.toml", "tools/postmono-posthog/**")
# Tables the builder consumes and drops, so the core's unknown-key check never sees them.
ADAPTER_TABLES = {"model": ("builder",), "producers": ("inputs",)}
# Lists of path globs the builder places itself, adding any `!`, so the core sees them only after they moved.
ADAPTER_LISTS = (("units", "extra_tests"), ("shared", "exclude"), ("shared", "reach_too"))
# Keys of [suites.django] that only the builder reads.
RUN_ELSEWHERE_KEYS = ("by", "job", "empty_ok")


class GroupComposer:
    """Joins paths-filter groups into one GlobSet that matches what any of them matches.

    GlobSet lets the last match decide, so an exclude of a later group would cancel an earlier group's include. Groups
    with excludes go first, and an exclude that could still cancel an earlier group's include is refused.
    """

    def __init__(self, overlaps: Any) -> None:
        self.overlaps = overlaps

    def compose(self, groups: list[FilterGroup]) -> list[str]:
        ordered = sorted(groups, key=lambda group: not group.excludes)
        patterns: list[str] = []
        earlier: list[str] = []
        for group in ordered:
            for exclude in group.excludes:
                for include in earlier:
                    if self.overlaps(exclude, include):
                        raise DiscoveryError(
                            f"filter {group.name!r} excludes {exclude!r}, which would cancel {include!r} of another"
                        )
            patterns.extend(group.as_globset())
            earlier.extend(group.includes)
        return patterns


def glob_overlap(left: str, right: str) -> bool:
    """Whether one path can match both globs. A conservative copy of the core's check: it may say yes when no path
    fits both, which only makes the composer refuse more."""
    if left == right:
        return True
    left_parts, right_parts = left.split("/"), right.split("/")
    if "**" in left_parts or "**" in right_parts:
        return True
    if len(left_parts) != len(right_parts):
        return False
    return all(a == b or "*" in a or "*" in b or "?" in a or "?" in b for a, b in zip(left_parts, right_parts))


def is_repo_path(path: str) -> bool:
    """A copy of the core's check: relative, with no empty, `.` or `..` segment, so the path stays inside the repo."""
    return "\0" not in path and all(part not in ("", ".", "..") for part in path.split("/"))


class ModelBuilder:
    def __init__(self, root: Path) -> None:
        self.root = root

    def decisions(self) -> dict[str, Any]:
        try:
            return tomllib.loads((self.root / POLICY).read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise DiscoveryError(f"cannot read {POLICY}: {error}") from error

    def build(self) -> dict[str, Any]:
        decisions = self.decisions()
        if "model" not in decisions:
            raise DiscoveryError(f"{POLICY} has no [model] table, so it is a full policy and needs no model")
        self._check_adapter_tables(decisions)
        model = copy.deepcopy(decisions)
        del model["model"]
        listed_inputs = model.pop("producers")["inputs"]
        workflow = WorkflowText(self.root / WORKFLOW)
        filters = PathsFilterReader(workflow, FILTER_JOB, FILTER_STEP).groups(
            [BACKEND_FILTER, *RUNTIME_FILTERS, SCHEMA_FILTER]
        )
        backend = filters[BACKEND_FILTER]
        pytest = PytestConfigReader(self.root).read()
        hoglint = HoglintConfigReader(self.root).files()
        units = model.setdefault("units", {})
        tree = UnitTreeReader(self.root).read(units.get("glob", ""))
        django = model.get("suites", {}).get(DJANGO_SUITE)
        if django is None:
            raise DiscoveryError(f"{POLICY} has no [suites.{DJANGO_SUITE}]")
        DjangoMatrixCheck(workflow, MATRIX_JOB).check(django.get("variants", []))
        run_elsewhere = self._run_elsewhere(django)
        argv = DjangoArgvReader(workflow, DJANGO_JOB).read(django.get("variants", []))
        RunElsewhereCheck(self.root).check(argv, run_elsewhere)
        empty_ok_kinds = django.pop("empty_ok_kinds")
        django["empty_ok"] = [
            f"{entry.path}/{kind}" for entry in run_elsewhere if entry.empty_ok for kind in empty_ok_kinds
        ]

        evidence_files = {name: source.get("file") for name, source in model.get("evidence", {}).items()}
        registered = ProducerRegistry(self.root, workflow, PLAN_JOB).read(evidence_files, listed_inputs)
        producers = sorted({path for producer in registered for path in (producer.script, *producer.inputs)})
        self._check_started(backend, [*producers, *pytest.plugin_files], SELF_PATHS)
        inert = [pattern.removeprefix("**/") for pattern in backend.excludes if pattern.startswith("**/*.")]

        schema = model.get("evidence", {}).get(SCHEMA_EVIDENCE)
        if schema is None:
            raise DiscoveryError(f"{POLICY} names no [evidence] {SCHEMA_EVIDENCE}")
        schema["triggers"] = list(filters[SCHEMA_FILTER].as_globset())

        admit = model.setdefault("admit", {})
        extra_admitted = [*SELF_PATHS, *producers, *pytest.plugin_files]
        admit["paths"] = [*backend.includes, *extra_admitted, *(f"!{pattern}" for pattern in backend.excludes)]
        admit["runtime"] = GroupComposer(glob_overlap).compose([filters[name] for name in RUNTIME_FILTERS])

        extra_tests = self._pop_strings(model, "units", "extra_tests")
        units["tests"] = [*pytest.test_globs(), *extra_tests]
        units["testless"] = UnitTestFileCheck(self.root, pytest.python_files).testless(tree.parent)
        django["empty_ok_beside"] = [f"**/{pattern}" for pattern in inert]

        loose = [f"{tree.parent}/*", *(f"!{tree.parent}/{pattern}" for pattern in inert)]
        run_all = model.setdefault("run_all", {})
        derived_run_all = [*SELF_PATHS, *hoglint, *producers, *tree.link_targets]
        run_all["paths"] = [*derived_run_all, *run_all.get("paths", []), *loose]

        shared = model.setdefault("shared", {})
        shared_excludes = self._pop_strings(model, "shared", "exclude")
        reach_too = set(self._pop_strings(model, "shared", "reach_too"))
        triggers = [
            pattern
            for source in model.get("evidence", {}).values()
            for pattern in source.get("triggers", [])
            if not pattern.startswith("!") and pattern not in reach_too
        ]
        # A row without a path is left for the core's check to refuse.
        inputs = [row["path"] for row in model.get("inputs", []) if isinstance(row.get("path"), str)]
        # Files directly in the unit parent run everything, and unit files belong to their unit, so a backend glob under
        # the parent never marks a shared file.
        outside_units = [pattern for pattern in backend.includes if not pattern.startswith(f"{tree.parent}/")]
        not_shared = [*triggers, *derived_run_all, *inputs, *shared_excludes]
        shared["paths"] = [*outside_units, *pytest.plugin_files, *(f"!{pattern}" for pattern in not_shared)]
        return model

    def _check_adapter_tables(self, decisions: dict[str, Any]) -> None:
        """Refuses what the builder consumes before it reads any source, as the core refuses its own tables."""
        for table, known in ADAPTER_TABLES.items():
            values = decisions.get(table)
            if not isinstance(values, dict):
                raise DiscoveryError(f"{POLICY} [{table}] must be a table")
            unknown = sorted(set(values) - set(known))
            if unknown:
                raise DiscoveryError(f"{POLICY} [{table}] has unknown keys {', '.join(unknown)}")
        builder = decisions["model"].get("builder")
        if not isinstance(builder, str) or not builder:
            raise DiscoveryError(f"{POLICY} [model] builder must be a non-empty string")
        for table, key in ADAPTER_LISTS:
            table_values = decisions.get(table, {})
            values = table_values.get(key) if isinstance(table_values, dict) else None
            if not isinstance(values, list) or not all(isinstance(value, str) and value for value in values):
                raise DiscoveryError(f"{POLICY} [{table}] {key} must be a list of non-empty strings")
            for value in values:
                if value.startswith("!") or not is_repo_path(value):
                    raise DiscoveryError(
                        f"{POLICY} [{table}] {key} names {value!r}, which is no relative path inside the repo"
                    )

        for script, inputs in decisions["producers"]["inputs"].items():
            if not isinstance(inputs, list) or not all(isinstance(value, str) and value for value in inputs):
                raise DiscoveryError(f"{POLICY} [producers.inputs] {script!r} must be a list of non-empty strings")
            for path in (script, *inputs):
                if path.startswith("!") or not is_repo_path(path):
                    raise DiscoveryError(
                        f"{POLICY} [producers.inputs] names {path!r}, which is no relative path inside the repo"
                    )

    def _run_elsewhere(self, django: dict[str, Any]) -> list[RunElsewhere]:
        """Reads and drops `run_elsewhere`: each subtree the Django job leaves to another workflow, the workflow file
        and job that runs it, and whether an empty selection is right for a change there."""
        table = django.pop("run_elsewhere", None)
        kinds = django.get("empty_ok_kinds")
        where = f"{POLICY} [suites.{DJANGO_SUITE}]"
        if not isinstance(table, dict) or not table:
            raise DiscoveryError(f"{where} run_elsewhere must be a table of subtrees")
        if not isinstance(kinds, list) or not all(isinstance(kind, str) and is_repo_path(kind) for kind in kinds):
            raise DiscoveryError(f"{where} empty_ok_kinds must be a list of relative globs")
        if "empty_ok" in django:
            raise DiscoveryError(f"{where} empty_ok is built from run_elsewhere; set empty_ok = true there")
        entries: list[RunElsewhere] = []
        for path, entry in sorted(table.items()):
            if not is_repo_path(path) or not isinstance(entry, dict):
                raise DiscoveryError(f"{where} run_elsewhere names {path!r}, which is no relative path with a table")
            unknown = sorted(set(entry) - set(RUN_ELSEWHERE_KEYS))
            workflow, job, empty_ok = entry.get("by"), entry.get("job"), entry.get("empty_ok", False)
            if unknown or not isinstance(workflow, str) or not is_repo_path(workflow):
                raise DiscoveryError(f"{where} run_elsewhere {path!r} needs `by` (a workflow path) and no other keys")
            if job is not None and not (isinstance(job, str) and job) or not isinstance(empty_ok, bool):
                raise DiscoveryError(f"{where} run_elsewhere {path!r} has a malformed job or empty_ok")
            entries.append(RunElsewhere(path=path, workflow=workflow, job=job, empty_ok=empty_ok))
        return entries

    def _check_started(self, backend: FilterGroup, files: list[str], globs: tuple[str, ...]) -> None:
        """Refuses a producer, a declared input, a pytest plugin or a PostMono path that the backend filter would not
        start the workflow for: a change to it alone would never run the plan job, so a broken one would land green."""
        for file in files:
            path = PurePosixPath(file)
            started = any(path.full_match(include) for include in backend.includes)
            if not started or any(path.full_match(exclude) for exclude in backend.excludes):
                raise DiscoveryError(f"the backend filter does not start the workflow for {file}")
        for glob in globs:
            if glob not in backend.includes:
                raise DiscoveryError(f"the backend filter does not list {glob}")

    def _pop_strings(self, model: dict[str, Any], table: str, key: str) -> list[str]:
        return model[table].pop(key)
