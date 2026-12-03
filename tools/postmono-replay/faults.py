# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Injects missing, malformed, incomplete and stale evidence and facts into replay cases.

For each case the candidate first plans with the case's own evidence, for every stage and both full-pass values.
Then each evidence file the case carries is broken one way at a time, and the case is planned again:

- a missing evidence file must widen the plan or leave it as it was: every item the intact plan runs still runs,
  or is deferred to a later stage, as a draft defers Django when its selector failed;
- a malformed, incomplete or stale file must be read as unknown: its plan runs everything the plan without the
  file runs, with no deferral allowed, so no part of a broken file can narrow anything;
- a file stamped with another base or head revision must be read as unknown the same way. The planner compares
  stamps only when it diffs two revisions itself, so these faults commit the case's diff as a base and a head
  revision in a separate copy of the case and plan it with --base and --head;
- either way the plan's evidence summary must name why the file was not used;
- every plan set, intact or broken, must pass the safety floor (floor.py), so a deferral lands on a stage that runs
  it even though the same broken file is present there;
- broken facts must make the candidate refuse the way replay.py accepts (exit 2, no plan, no traceback) and say
  why, so CI runs its full fallback. A crash on broken facts is a bug, not a refusal.

The tool fails when no case loads or `--only` selects none.

Stale evidence here means a file in another format version, or one stamped with another revision. An unstamped file
that describes another revision cannot be told apart from current evidence by the planner.

    uv run --no-project tools/postmono-replay/faults.py --model model.json --cases tools/postmono-replay/cases \
        --cases $CORPUS/postmono/oracle --cases $CORPUS/postmono/recorded

It reads cases and snapshots the way replay.py does.
"""

import sys
import json
import argparse
import tempfile
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from case_paths import is_repo_path
from floor import SafetyFloor
from replay import DEFAULT_CANDIDATE, EVIDENCE_DIR, REPO_DIR, Case, ExecutedSet, Policy, load_cases, refused_on_purpose

GRAPH = "hoglint-evidence.json"
SELECTOR = "selection.postmono.json"
LINKS = "links.json"
SOURCE_OF_FILE = {
    GRAPH: "graph",
    SELECTOR: "selector",
    "schema-impact.json": "schema",
    "lib-importers.json": "libs",
    LINKS: "links",
}
REMOVE = None
# A full SHA that no case's history has.
STALE_SHA = "0" * 40
Plans = dict[tuple[str, bool], dict[str, Any] | None]


@dataclass(frozen=True)
class EvidenceFault:
    """One way to break one evidence file. `change` returns the new file text, or REMOVE."""

    name: str
    applies_to: tuple[str, ...]
    change: Callable[[dict[str, Any]], str | None]

    def applies(self, file: str) -> bool:
        return not self.applies_to or file in self.applies_to


def with_fields(data: dict[str, Any], **fields: Any) -> str:
    return json.dumps({**data, **fields})


def first_unit_watched_as_string(data: dict[str, Any]) -> str:
    units = dict(data.get("units", {}))
    for unit, entry in units.items():
        units[unit] = {**entry, "watched": "products/x/backend/facade/api.py"}
        break
    return with_fields(data, units=units)


MISSING = EvidenceFault("missing", (), lambda data: REMOVE)
# `missing` comes first: every other fault is compared with the plan that has no file at all.
EVIDENCE_FAULTS = (
    MISSING,
    EvidenceFault("unreadable", (), lambda data: "{not json"),
    EvidenceFault("not_an_object", (), lambda data: "[]"),
    EvidenceFault("stale_format", (), lambda data: with_fields(data, format=2)),
    EvidenceFault(
        "incomplete",
        (GRAPH, "schema-impact.json", "lib-importers.json"),
        lambda data: with_fields(data, complete=False),
    ),
    EvidenceFault("selector_failed", (SELECTOR,), lambda data: with_fields(data, status="failed", reason="injected")),
    EvidenceFault("unknown_status", (SELECTOR,), lambda data: with_fields(data, status="partial")),
    EvidenceFault("watched_not_a_list", (GRAPH,), first_unit_watched_as_string),
    EvidenceFault("imports_not_lists", (GRAPH,), lambda data: with_fields(data, imports={"a": "b"})),
    EvidenceFault("covers_not_a_list", (GRAPH,), lambda data: with_fields(data, covers="**/*.py")),
    EvidenceFault(
        "subset_not_lists", (SELECTOR,), lambda data: with_fields(data, subset={"core": "posthog/test/test_a.py"})
    ),
    EvidenceFault("full_run_not_a_list", (SELECTOR,), lambda data: with_fields(data, full_run="settings")),
    EvidenceFault(
        "targets_not_a_list",
        ("schema-impact.json", "lib-importers.json"),
        lambda data: with_fields(data, targets="django"),
    ),
    EvidenceFault("links_not_pairs", (LINKS,), lambda data: with_fields(data, links=["products/x/CLAUDE.md"])),
)
# Planned in git mode against the plan without the file, also in git mode.
STAMP_FAULTS = (
    EvidenceFault("head_stamp_stale", (), lambda data: with_fields(data, head=STALE_SHA)),
    EvidenceFault("base_stamp_stale", (), lambda data: with_fields(data, base=STALE_SHA)),
)

# Facts the candidate must refuse: (name, facts file text or REMOVE). The stage comes from the case.
FACTS_FAULTS: tuple[tuple[str, Callable[[dict[str, Any]], str | None]], ...] = (
    ("facts_missing", lambda facts: REMOVE),
    ("facts_unreadable", lambda facts: "{not json"),
    ("facts_not_an_object", lambda facts: json.dumps([facts["stage"]])),
    ("facts_unknown_stage", lambda facts: json.dumps({**facts, "stage": "no-such-stage"})),
    ("facts_full_pass_not_bool", lambda facts: json.dumps({**facts, "full_pass": "yes"})),
    ("facts_skips_not_reasons", lambda facts: json.dumps({**facts, "skips": ["surveys"]})),
)


@dataclass(frozen=True, kw_only=True, slots=True)
class PlanPart:
    """A whole target (variant "") or one suite variant of it."""

    target: str
    variant: str = ""


def deferred_parts(plan: dict[str, Any]) -> set[PlanPart]:
    """The targets a plan defers, and the suite variants it defers or narrows."""
    parts: set[PlanPart] = set()
    for target, entry in plan["targets"].items():
        if entry["verdict"] == "deferred":
            parts.add(PlanPart(target=target))
        for variant, decision in entry.get("variants", {}).items():
            if decision["run"] == "deferred" or decision.get("rest_later"):
                parts.add(PlanPart(target=target, variant=variant))
    return parts


@dataclass(frozen=True, kw_only=True, slots=True)
class PickResult:
    plan: dict[str, Any] | None
    returncode: int
    stderr: str


@dataclass(frozen=True, kw_only=True, slots=True)
class Revisions:
    """The base and head commits a case's diff was rebuilt as."""

    base: str
    head: str


class CaseHistory:
    """Commits a case's diff in its materialized repo as a base and a head revision, so `git diff` gives the case's
    diff back and the candidate can plan it in git mode."""

    STATUSES = ("A", "D", "M")

    def _git(self, repo: Path, *args: str, stdin: str | None = None) -> str:
        # The scratch repo must not pick up the caller's signing or hooks, and a path is never a glob.
        command = ["git", "-c", "user.name=postmono-faults", "-c", "user.email=faults@example.com"]
        command += ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "--literal-pathspecs", *args]
        return subprocess.run(command, cwd=repo, input=stdin, capture_output=True, text=True, check=True).stdout.strip()

    def _commit(self, repo: Path, files: list[str], message: str) -> str:
        if files:
            pathspecs = "".join(f"{file}\0" for file in files)
            self._git(repo, "add", "--force", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=pathspecs)
        self._git(repo, "commit", "--quiet", "--allow-empty", "-m", message)
        return self._git(repo, "rev-parse", "HEAD")

    def commit(self, repo: Path, diff: list[str]) -> Revisions | None:
        """The base and head SHAs, or None when the diff has a line this cannot rebuild as the same diff."""
        pairs: list[tuple[str, str]] = []
        for line in diff:
            status, _, file = line.partition("\t")
            # Each path is written under `repo`, so one that leaves it would overwrite a file outside.
            if status not in self.STATUSES or file.startswith('"') or not is_repo_path(file):
                return None
            pairs.append((status, file))
        try:
            self._git(repo, "init", "--quiet")
            before = [file for status, file in pairs if status != "A"]
            for file in before:
                (repo / file).parent.mkdir(parents=True, exist_ok=True)
                (repo / file).write_text("base\n")
            base = self._commit(repo, before, "base")
            for status, file in pairs:
                if status == "D":
                    (repo / file).unlink()
                    continue
                (repo / file).parent.mkdir(parents=True, exist_ok=True)
                (repo / file).write_text("head\n")
            head = self._commit(repo, [file for _, file in pairs], "head")
        except (OSError, subprocess.CalledProcessError):
            return None
        return Revisions(base=base, head=head)


class Picker:
    """Runs the candidate on a materialized case with a facts file written as given."""

    def __init__(self, command: list[str], policy: Policy) -> None:
        self.command = command
        self.policy = policy

    def plan(self, workdir: Path, facts_text: str | None, name: str, revisions: Revisions | None = None) -> PickResult:
        """Plans the case's diff file, or with `revisions` the base and head commits of its repo."""
        facts_file = workdir / f"facts-{name}.json"
        facts_file.unlink(missing_ok=True)
        if facts_text is not None:
            facts_file.write_text(facts_text)
        out = workdir / f"plan-{name}.json"
        out.unlink(missing_ok=True)
        args = ["pick", "--root", str(workdir / REPO_DIR), self.policy.flag(), str(workdir / self.policy.file_name())]
        args += ["--evidence-dir", str(workdir / EVIDENCE_DIR)]
        if revisions is None:
            args += ["--diff-file", str(workdir / "diff.txt")]
        else:
            args += ["--base", revisions.base, "--head", revisions.head]
        args += ["--facts", str(facts_file), "--out", str(out)]
        result = subprocess.run([*self.command, *args], capture_output=True, text=True)
        plan = json.loads(out.read_text()) if out.exists() else None
        return PickResult(plan=plan, returncode=result.returncode, stderr=result.stderr.strip())


class FaultInjection:
    def __init__(self, picker: Picker, floor: SafetyFloor | None = None) -> None:
        self.picker = picker
        self.policy = picker.policy
        self.floor = floor or SafetyFloor()
        self.stages = self.policy.stages

    def _plans(self, case: Case, workdir: Path, label: str, revisions: Revisions | None = None) -> Plans:
        plans: Plans = {}
        for stage in self.stages:
            for full_pass in (False, True):
                facts = json.dumps({**case.facts, "stage": stage, "full_pass": full_pass})
                name = f"{label}-{stage}-{full_pass}"
                plans[stage, full_pass] = self.picker.plan(workdir, facts, name, revisions).plan
        return plans

    def run_case(self, case: Case) -> list[str]:
        problems: list[str] = []
        with tempfile.TemporaryDirectory(prefix="postmono-faults-") as directory:
            workdir = Path(directory)
            case.materialize(workdir, self.policy, self.policy.unit_glob)
            intact = self._plans(case, workdir, "intact")
            problems.extend(f"intact: FLOOR {violation}" for violation in self.floor.check(case.data, intact))
            for file, data in sorted(case.data.get("evidence", {}).items()):
                if data is None:
                    continue
                missing: Plans = {}
                for fault in EVIDENCE_FAULTS:
                    if not fault.applies(file):
                        continue
                    plans = self._broken_plans(case, workdir, file, data, fault)
                    floor = self.floor.check(case.data, plans)
                    problems.extend(f"{file} {fault.name}: FLOOR {violation}" for violation in floor)
                    if fault is MISSING:
                        missing = plans
                        problems.extend(self._compare(file, fault, intact, plans, "the intact plan"))
                    else:
                        problems.extend(self._compare(file, fault, missing, plans, "the plan without the file"))
                (workdir / EVIDENCE_DIR / file).write_text(json.dumps(data))
            problems.extend(self._facts_faults(case, workdir))
        problems.extend(self._stamp_faults(case))
        return [f"{case.id}: {problem}" for problem in problems]

    def _stamp_faults(self, case: Case) -> list[str]:
        evidence = {file: data for file, data in sorted(case.data.get("evidence", {}).items()) if data is not None}
        if not evidence:
            return []
        problems: list[str] = []
        with tempfile.TemporaryDirectory(prefix="postmono-stamps-") as directory:
            workdir = Path(directory)
            case.materialize(workdir, self.policy, self.policy.unit_glob)
            revisions = CaseHistory().commit(workdir / REPO_DIR, case.data["diff"])
            if revisions is None:
                return ["stamp faults: cannot commit the diff as a base and a head revision"]
            for file, data in evidence.items():
                missing = self._broken_plans(case, workdir, file, data, MISSING, revisions)
                for fault in STAMP_FAULTS:
                    plans = self._broken_plans(case, workdir, file, data, fault, revisions)
                    floor = self.floor.check(case.data, plans)
                    problems.extend(f"{file} {fault.name}: FLOOR {violation}" for violation in floor)
                    problems.extend(self._compare(file, fault, missing, plans, "the plan without the file"))
                (workdir / EVIDENCE_DIR / file).write_text(json.dumps(data))
        return problems

    def _broken_plans(
        self,
        case: Case,
        workdir: Path,
        file: str,
        data: dict[str, Any],
        fault: EvidenceFault,
        revisions: Revisions | None = None,
    ) -> Plans:
        text = fault.change(data)
        path = workdir / EVIDENCE_DIR / file
        path.unlink(missing_ok=True)
        if text is not None:
            path.write_text(text)
        return self._plans(case, workdir, f"{file}-{fault.name}", revisions)

    def _compare(
        self, file: str, fault: EvidenceFault, reference: Plans, broken: Plans, reference_name: str
    ) -> list[str]:
        """Every item the reference plan runs must still run, and the plan must say why it did not use the file.

        Only a missing file may defer an item instead: a broken file must run everything the plan without it runs.
        """
        problems: list[str] = []
        source = SOURCE_OF_FILE.get(file, file)
        for (stage, full_pass), plan in broken.items():
            where = f"{file} {fault.name} @ {stage} full_pass={str(full_pass).lower()}"
            before = reference[stage, full_pass]
            if plan is None or before is None:
                problems.append(f"{where}: no plan")
                continue
            kept = ExecutedSet.from_plan(plan)
            deferred = deferred_parts(plan) if fault is MISSING else set()
            dropped = sorted(
                item.label()
                for item in ExecutedSet.from_plan(before).items
                if not kept.covers(item)
                and not {PlanPart(target=item.target), PlanPart(target=item.target, variant=item.variant)} & deferred
            )
            if dropped:
                problems.append(f"{where}: NARROWER than {reference_name}, dropped {dropped[:5]}")
            if not self._says_why(plan, source):
                problems.append(f"{where}: the plan does not say why {file} was not used")
        return problems

    def _says_why(self, plan: dict[str, Any], source: str) -> bool:
        summary = plan.get("evidence", {}).get(source)
        if summary is None:
            return False
        if "status" in summary:
            return summary["status"] != "ok" and bool(summary["reason"])
        return bool(summary["reason"])

    def _facts_faults(self, case: Case, workdir: Path) -> list[str]:
        problems: list[str] = []
        for name, change in FACTS_FAULTS:
            result = self.picker.plan(workdir, change(case.facts), name)
            if result.plan is not None:
                problems.append(f"{name}: wrote a plan from facts it should refuse")
            elif not refused_on_purpose(result.returncode, False, result.stderr) or not result.stderr:
                problems.append(
                    f"{name}: wrote no plan but did not refuse with a reason (exit {result.returncode}): "
                    f"{result.stderr[-300:] or 'no output'}"
                )
        return problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    policy = parser.add_mutually_exclusive_group(required=True)
    policy.add_argument("--config", type=Path, help="a full policy file (TOML) the candidate plans with")
    policy.add_argument("--model", type=Path, help="a model built by tools/postmono-posthog (JSON) to plan with")
    parser.add_argument(
        "--cases",
        type=Path,
        action="append",
        required=True,
        help="a directory of case JSON files, searched recursively; repeat it to add the corpus folders",
    )
    parser.add_argument("--only", help="run only cases whose id contains this text")
    parser.add_argument("--candidate", nargs="+", help="the planner command (default: the installed postmono package)")
    args = parser.parse_args()
    cases = load_cases(args.cases)
    cases = [case for case in cases if not args.only or args.only in case.id]
    if not cases:
        matching = f" matching --only {args.only!r}" if args.only else ""
        directories = ", ".join(str(directory) for directory in args.cases)
        sys.stdout.write(f"FAILED: no case{matching} loaded from {directories}\n")
        sys.exit(1)
    injection = FaultInjection(Picker(args.candidate or DEFAULT_CANDIDATE, Policy(args.model or args.config)))
    problems: list[str] = []
    for case in cases:
        problems.extend(injection.run_case(case))
    faults_per_case = len(EVIDENCE_FAULTS) + len(STAMP_FAULTS) + len(FACTS_FAULTS)
    sys.stdout.write(f"{len(cases)} cases, up to {faults_per_case} faults each: {len(problems)} problems\n")
    sys.stdout.write("".join(f"  {problem}\n" for problem in problems))
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
