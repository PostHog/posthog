"""Checks plans against the safety floor: expectations that come from neither the old selector nor the policy.

Agreement with turbo-discover.js can preserve a bug both planners share, and a policy mistake moves the planner and
anything that reads the policy together. The floor is a small reviewed table (safety_floor.toml) of what a plan must
run for a kind of change, plus invariants that hold for every diff:

- every stage the floor names has plans, so a renamed or dropped stage fails instead of turning its checks off;
- a stage in `full_plan` defers and narrows nothing;
- a stage in `everything` runs every unit and every suite variant the floor lists in full;
- every deferral names a later stage and lands: following `later` and `rest_later` from stage to stage reaches a
  plan that runs the target, and for a suite every variant the floor lists, in full, never one where it is
  unaffected, and never loops;
- an admitted file that no reach evidence names and no floor rule claims runs everything at the `full_plan`
  stages. Admission and claims come from safety_floor.toml, never from the plan. A file in a unit's directory is
  owned only through a rule, so a unit-owned file that no rule claims runs everything too.

A `skipped` verdict counts as running only for an operator skip that the case's facts list.

The floor reads the case's diff, units, facts and selector evidence, and the candidate's plans. Suite ids, variants,
stage names and admission come from safety_floor.toml alone. It shares no code with the planner, and its globs use
pathlib's matching.
"""

import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

DEFAULT_FLOOR = Path(__file__).resolve().parent / "safety_floor.toml"
SELECTOR_EVIDENCE = "selection.postmono.json"
Plans = dict[tuple[str, bool], dict[str, Any] | None]


def matches(file: str, patterns: list[str]) -> bool:
    path = PurePosixPath(file)
    return any(path.full_match(pattern) for pattern in patterns)


@dataclass(frozen=True)
class FloorRule:
    name: str
    why: str
    paths: list[str]
    excludes: list[str]
    statuses: list[str]
    stages: list[str]
    full_pass: list[bool]
    expect: list[str]
    readers: list[str]
    admitted_only: bool
    beside_started: bool

    @classmethod
    def of(cls, data: dict[str, Any]) -> "FloorRule":
        full_pass = data.get("full_pass")
        if data.get("admitted_only") and data.get("beside_started"):
            raise ValueError(f"floor rule {data['name']!r} sets both admitted_only and beside_started")
        return cls(
            name=data["name"],
            why=data["why"],
            paths=data["paths"],
            excludes=data.get("excludes", []),
            statuses=data.get("statuses", []),
            stages=data["stages"],
            full_pass=[False, True] if full_pass is None else [full_pass],
            expect=data["expect"],
            readers=data.get("readers", []),
            admitted_only=data.get("admitted_only", False),
            beside_started=data.get("beside_started", False),
        )

    def claims(self, status: str, file: str) -> bool:
        return (
            matches(file, self.paths)
            and not matches(file, self.excludes)
            and (not self.statuses or status[0] in self.statuses)
        )

    def fired_by(self, diff: list[tuple[str, str]]) -> list[str]:
        return [file for status, file in diff if self.claims(status, file)]


@dataclass(frozen=True)
class Admission:
    """The files the backend test jobs act on. `runtime` files are admitted even when `excludes` matches them.

    `start_only` files start the backend jobs too, but no backend test reads them, so they are not admitted.
    """

    paths: list[str]
    excludes: list[str]
    runtime: list[str]
    runtime_excludes: list[str]
    evidence_named: list[str]
    start_only: list[str]
    start_only_excludes: list[str]

    @classmethod
    def of(cls, data: dict[str, Any]) -> "Admission":
        return cls(
            paths=data["paths"],
            excludes=data.get("excludes", []),
            runtime=data.get("runtime", []),
            runtime_excludes=data.get("runtime_excludes", []),
            evidence_named=data.get("evidence_named", []),
            start_only=data.get("start_only", []),
            start_only_excludes=data.get("start_only_excludes", []),
        )

    def admits(self, file: str) -> bool:
        if matches(file, self.runtime) and not matches(file, self.runtime_excludes):
            return True
        return matches(file, self.paths) and not matches(file, self.excludes)

    def starts_jobs(self, file: str) -> bool:
        if self.admits(file):
            return True
        return matches(file, self.start_only) and not matches(file, self.start_only_excludes)


class PlanView:
    """What one plan runs, judged against the floor's own suite variants."""

    def __init__(self, plan: dict[str, Any], suites: dict[str, list[str]], operator_skips: set[str]) -> None:
        self.plan = plan
        self.targets: dict[str, Any] = plan["targets"]
        self.suites = suites
        self.operator_skips = operator_skips

    def _skipped_by_operator(self, target: str) -> bool:
        return self.targets.get(target, {}).get("verdict") == "skipped" and target in self.operator_skips

    def runs(self, target: str) -> bool:
        if self._skipped_by_operator(target):
            return True
        entry = self.targets.get(target, {})
        if entry.get("verdict") != "run":
            return False
        if target not in self.suites:
            return True
        variants = entry.get("variants", {})
        return any(self._variant_runs(variants.get(variant, {})) for variant in self.suites[target])

    @staticmethod
    def _variant_runs(decision: dict[str, Any]) -> bool:
        # A subset without files starts the variant's job but runs no test in it.
        return decision.get("run") == "full" or (decision.get("run") == "subset" and bool(decision.get("files")))

    def runs_in_full(self, target: str) -> bool:
        if self._skipped_by_operator(target):
            return True
        entry = self.targets.get(target, {})
        if entry.get("verdict") != "run":
            return False
        if target not in self.suites:
            return True
        variants = entry.get("variants", {})
        return all(variants.get(variant, {}).get("run") == "full" for variant in self.suites[target])


class SafetyFloor:
    def __init__(self, path: Path = DEFAULT_FLOOR) -> None:
        data = tomllib.loads(path.read_text())
        self.everything: list[str] = data["stages"]["everything"]
        self.full_plan: list[str] = data["stages"]["full_plan"]
        self.suites: dict[str, list[str]] = {suite: entry["variants"] for suite, entry in data["suites"].items()}
        self.admission = Admission.of(data["admission"])
        self.rules = [FloorRule.of(rule) for rule in data.get("rule", [])]

    def named_stages(self) -> set[str]:
        return {*self.everything, *self.full_plan, *(stage for rule in self.rules for stage in rule.stages)}

    def check(self, case_data: dict[str, Any], plans: Plans) -> list[str]:
        planned_stages = {stage for stage, _ in plans}
        violations = [
            f"the floor names stage {stage!r}, which no plan exists for"
            for stage in sorted(self.named_stages() - planned_stages)
        ]
        units: list[str] = case_data["units"]
        # A plan keys units and suites in one targets table, so a unit named like a suite hides one of the two.
        violations += [f"unit {unit} has the id of a suite" for unit in units if unit in self.suites]
        diff = [tuple(line.split("\t", 1)) for line in case_data["diff"]]
        skips = case_data["facts"].get("skips", {})
        operator_skips = set(skips) if isinstance(skips, dict) else set()
        unclaimed = self._unclaimed(diff)
        unselected = self._unselected_variants(case_data)
        for (stage, full_pass), plan in sorted(plans.items()):
            if plan is None:
                continue
            where = f"{stage} full_pass={str(full_pass).lower()}"
            view = PlanView(plan, self.suites, operator_skips)
            problems = self._invariants(stage, view, units, unclaimed)
            problems += self._deferrals(stage, view, plans, unselected)
            violations.extend(f"{where}: {problem}" for problem in problems)
            for rule in self.rules:
                if stage not in rule.stages or full_pass not in rule.full_pass:
                    continue
                for file in self._fired(rule, diff):
                    problems = self._expect(rule, file, view, units)
                    violations.extend(f"{where}: {rule.name} ({file}): {problem}" for problem in problems)
        return violations

    def _fired(self, rule: FloorRule, diff: list[tuple[str, str]]) -> list[str]:
        files = rule.fired_by(diff)
        if rule.admitted_only:
            return [file for file in files if self.admission.admits(file)]
        if rule.beside_started:
            if not any(self.admission.starts_jobs(file) for _, file in diff):
                return []
            return [file for file in files if not self.admission.admits(file)]
        return files

    def _unclaimed(self, diff: list[tuple[str, str]]) -> list[str]:
        """Admitted files that no reach evidence names and no floor rule claims."""
        unclaimed: list[str] = []
        for status, file in diff:
            if not self.admission.admits(file) or matches(file, self.admission.evidence_named):
                continue
            # A beside_started rule never fires for an admitted file, so it cannot claim one.
            if any(rule.claims(status, file) for rule in self.rules if not rule.beside_started):
                continue
            unclaimed.append(file)
        return unclaimed

    def _unselected_variants(self, case_data: dict[str, Any]) -> set[str]:
        """Suite variants a trusted selector names no test file for, so a plan may defer them to no stage."""
        selector = case_data.get("evidence", {}).get(SELECTOR_EVIDENCE)
        if not isinstance(selector, dict) or selector.get("status") != "ok":
            return set()
        subset = selector.get("subset", {})
        return {variant for variants in self.suites.values() for variant in variants if not subset.get(variant)}

    def _invariants(self, stage: str, view: PlanView, units: list[str], unclaimed: list[str]) -> list[str]:
        problems: list[str] = []
        if stage in self.full_plan:
            for target, entry in view.targets.items():
                if entry["verdict"] == "deferred":
                    problems.append(f"the full plan defers {target}")
                for variant, decision in entry.get("variants", {}).items():
                    if decision["run"] != "full":
                        problems.append(f"the full plan runs {target}:{variant} as {decision['run']}")
            if unclaimed:
                because = f"admitted file {unclaimed[0]}, which no floor rule claims,"
                problems.extend(self._everything_runs(view, units, because))
        if stage in self.everything:
            problems.extend(self._everything_runs(view, units, "an everything stage"))
        return problems

    def _everything_runs(self, view: PlanView, units: list[str], because: str) -> list[str]:
        problems = [f"{because} does not run unit {unit}" for unit in units if not view.runs(unit)]
        problems += [f"{because} does not run {suite} in full" for suite in self.suites if not view.runs_in_full(suite)]
        return problems

    def _deferrals(self, stage: str, view: PlanView, plans: Plans, unselected: set[str]) -> list[str]:
        problems: list[str] = []
        skips = view.operator_skips
        for target, entry in view.targets.items():
            if entry["verdict"] == "deferred":
                problems.extend(self._lands(target, None, entry.get("later", []), plans, skips, [stage]))
            for variant, decision in entry.get("variants", {}).items():
                if decision["run"] == "deferred":
                    if not decision.get("later") and variant in unselected:
                        continue
                    problems.extend(self._lands(target, variant, decision.get("later", []), plans, skips, [stage]))
                elif decision.get("rest_later"):
                    problems.extend(self._lands(target, variant, decision["rest_later"], plans, skips, [stage]))
        return problems

    def _lands(
        self,
        target: str,
        variant: str | None,
        later: list[str],
        plans: Plans,
        operator_skips: set[str],
        path: list[str],
    ) -> list[str]:
        """Follows a deferral through each later stage, under both full-pass values, until a plan runs it in full."""
        label = f"{target}:{variant}" if variant else target
        if not later:
            return [f"{label} is deferred to no stage ({' -> '.join(path)})"]
        problems: list[str] = []
        for stage in later:
            if stage in path:
                problems.append(f"{label} is deferred in a loop: {' -> '.join([*path, stage])}")
                continue
            for full_pass in (False, True):
                if (stage, full_pass) not in plans:
                    problems.append(f"{label} is deferred to {stage!r}, which no plan exists for")
                    continue
                plan = plans[stage, full_pass]
                if plan is None:
                    continue
                entry = plan["targets"].get(target, {"verdict": "unaffected"})
                problems.extend(
                    self._landing(label, target, variant, stage, entry, plans, operator_skips, [*path, stage])
                )
        return problems

    def _landing(
        self,
        label: str,
        target: str,
        variant: str | None,
        stage: str,
        entry: dict[str, Any],
        plans: Plans,
        operator_skips: set[str],
        path: list[str],
    ) -> list[str]:
        verdict = entry["verdict"]
        if verdict == "skipped" and target in operator_skips:
            return []
        if verdict == "deferred":
            return self._lands(target, variant, entry.get("later", []), plans, operator_skips, path)
        if verdict != "run":
            return [f"{label} is deferred to {stage!r}, where it is {verdict} ({' -> '.join(path)})"]
        if variant is None and target not in self.suites:
            return []
        if variant is None:
            problems: list[str] = []
            for suite_variant in self.suites[target]:
                problems += self._landing(
                    f"{label}:{suite_variant}", target, suite_variant, stage, entry, plans, operator_skips, path
                )
            return problems
        decision = entry.get("variants", {}).get(variant, {"run": "missing"})
        if decision["run"] == "full":
            return []
        later = decision.get("later") if decision["run"] == "deferred" else decision.get("rest_later")
        if not later:
            return [f"{label} is deferred to {stage!r}, which runs it as {decision['run']} and defers nothing"]
        return self._lands(target, variant, later, plans, operator_skips, path)

    def _expect(self, rule: FloorRule, file: str, view: PlanView, units: list[str]) -> list[str]:
        owner = file.split("/")[1] if file.startswith("products/") and file.count("/") > 1 else None
        expected_units: set[str] = set()
        problems: list[str] = []
        for expectation in rule.expect:
            if expectation == "every_unit":
                expected_units.update(units)
            elif expectation == "owner" and owner in units:
                expected_units.add(owner)
            elif expectation == "readers":
                expected_units.update(reader for reader in rule.readers if reader in units)
            elif expectation == "suite_full":
                problems += [f"{suite} does not run in full" for suite in self.suites if not view.runs_in_full(suite)]
            elif expectation == "suite_runs":
                problems += [f"{suite} does not run" for suite in self.suites if not view.runs(suite)]
        problems += [f"unit {unit} does not run" for unit in sorted(expected_units) if not view.runs(unit)]
        return problems
