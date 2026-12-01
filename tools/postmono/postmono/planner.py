from typing import Any

from postmono.config import KINDS, UNITS_GROUP, Config, ConfigError, DeferRow, Stage, Suite
from postmono.inputs import ChangeSet, EvidenceSet, Facts, InputError, Inventory, SelectorEvidence

PLAN_FORMAT = 1
# The kinds a trusted selector's subset can stand in for, so they make the selected tests an obligation of their own.
NARROWABLE_KINDS = ("outside_selector", "test_cascade", "unit_cascade", "model_cascade")
REACHED_KINDS = ("changed", "input", "dependent", "transitive_dependent")


class Obligations:
    """What each target must run before any stage defers anything, with the files or reasons behind it."""

    def __init__(self, targets: list[str]) -> None:
        self.targets = targets
        self.by_target: dict[str, dict[str, set[str]]] = {target: {} for target in targets}

    def add(self, target: str, kind: str, witnesses: list[str] | tuple[str, ...]) -> None:
        self.by_target[target].setdefault(kind, set()).update(witnesses)

    def add_all(self, kind: str, witnesses: list[str] | tuple[str, ...], skip: str | None = None) -> None:
        for target in self.targets:
            if target != skip:
                self.add(target, kind, witnesses)

    def kinds(self, target: str) -> set[str]:
        return set(self.by_target[target])

    def convert(self, target: str, kinds: tuple[str, ...], into: str, extra: tuple[str, ...] = ()) -> None:
        for kind in kinds:
            witnesses = self.by_target[target].pop(kind, None)
            if witnesses is not None:
                self.add(target, into, [*witnesses, *extra])

    def listed(self, target: str) -> list[dict[str, Any]]:
        entries = self.by_target[target]
        return [{"kind": kind, "witness": sorted(entries[kind])} for kind in KINDS if kind in entries]


class ObligationBuilder:
    """Builds the full plan's obligations from the diff, the policy and the evidence."""

    def __init__(self, config: Config, inventory: Inventory, changes: ChangeSet, evidence: EvidenceSet) -> None:
        self.config = config
        self.inventory = inventory
        self.changes = changes
        self.evidence = evidence
        self.suite_ids = [suite.id for suite in config.suites]
        self.obligations = Obligations([*inventory.ids, *self.suite_ids])
        self.admitted: list[str] = []
        self.unclaimed: list[str] = []
        self.shared_changed = False
        self.triggered: dict[str, list[str]] = {}

    def build(self) -> Obligations:
        self.admitted = [file for file in self.changes.files if self.config.admits(file)]
        unit_files: dict[str, list[str]] = {}
        shared_files: list[str] = []
        for file in self.admitted:
            claimed = self._claim_by_rules(file)
            owner = self.inventory.owner_of(file)
            if owner is not None:
                claimed = True
                self.obligations.add(owner, "changed", [file])
                if not self.config.data.match(file):
                    unit_files.setdefault(owner, []).append(file)
            elif self.config.shared.match(file):
                claimed = True
                shared_files.append(file)
            if not claimed:
                self.unclaimed.append(file)
        for file in self.unclaimed:
            self.obligations.add_all("uncertain", [file])
        for owner, files in sorted(unit_files.items()):
            self._unit_cascade(owner, files)
        self._shared(shared_files)
        self._reach()
        self._selected()
        self._trust()
        return self.obligations

    def _claim_by_rules(self, file: str) -> bool:
        claimed = False
        if self.config.run_all.match(file):
            claimed = True
            self.obligations.add_all("run_all", [file])
        for rule in self.config.inputs:
            if not rule.paths.match(file):
                continue
            claimed = True
            for unit in rule.units:
                if unit not in self.inventory.ids:
                    raise ConfigError(f"[[inputs]] names {unit!r}, which is no unit directory")
                self.obligations.add(unit, "input", [file])
        for source in self.config.evidence_of_kind("reach"):
            if source.triggers.match(file):
                claimed = True
                self.triggered.setdefault(source.name, []).append(file)
        return claimed

    def _cascade_kind(self, file: str) -> str:
        return "model_cascade" if self.config.models.match(file) else "unit_cascade"

    def _unit_cascade(self, owner: str, files: list[str]) -> None:
        graph = self.evidence.graph
        if not graph.usable():
            self.obligations.add_all("uncertain", files)
            return
        code = [file for file in files if not self.config.tests.match(file)]
        importers = graph.importers({owner})
        if owner not in graph.isolated:
            if not code:
                self.obligations.add_all("test_cascade", files, skip=owner)
            for file in code:
                self.obligations.add_all(self._cascade_kind(file), [file], skip=owner)
            for importer in importers:
                self.obligations.add(importer, "dependent", files)
            return
        watched = graph.watched.get(owner, frozenset())
        contract = [
            file for file in code if file in watched or file in self.changes.deleted or not graph.covers.match(file)
        ]
        if not contract:
            return
        for file in contract:
            for suite_id in self.suite_ids:
                self.obligations.add(suite_id, self._cascade_kind(file), [file])
        for importer, hops in importers.items():
            self.obligations.add(importer, "dependent" if hops == 1 else "transitive_dependent", contract)

    def _shared(self, files: list[str]) -> None:
        if not files:
            return
        self.shared_changed = True
        for unit in self.inventory.ids:
            self.obligations.add(unit, "outside_selector", files)
        for suite in self.config.suites:
            self.obligations.add(suite.id, "outside_selector", files)
            selector = self._selector(suite.subset_from)
            if selector is None or not selector.trusted() or selector.files():
                continue
            unexpected = [file for file in files if not suite.empty_ok.match(file)]
            if unexpected:
                self.obligations.add(suite.id, "uncertain", [f"{file} selects no test" for file in unexpected])

    def _reach(self) -> None:
        for name, files in sorted(self.triggered.items()):
            reach = self.evidence.reach[name]
            if not (reach.present and reach.complete):
                self.obligations.add_all("uncertain", files)
                continue
            for target in sorted(reach.targets):
                if target in self.obligations.targets:
                    self.obligations.add(target, "reach", files)
                else:
                    self.obligations.add_all("uncertain", [f"{name} names unknown target {target}"])

    def _selector(self, name: str | None) -> SelectorEvidence | None:
        if name is None:
            return None
        return self.evidence.selectors.get(name)

    def _selected(self) -> None:
        for suite in self.config.suites:
            selector = self._selector(suite.subset_from)
            if selector is None or not selector.trusted() or not selector.files():
                continue
            if self.obligations.kinds(suite.id) & set(NARROWABLE_KINDS):
                self.obligations.add(suite.id, "selected", selector.files())
        selector = self._selector(self.config.units_subset_from)
        if selector is None or not selector.trusted():
            return
        for unit in sorted(selector.units & set(self.inventory.ids)):
            if self.obligations.kinds(unit) & set(NARROWABLE_KINDS):
                self.obligations.add(unit, "selected", [f"{self.config.units_subset_from} names {unit}"])

    def _trust(self) -> None:
        for suite in self.config.suites:
            self._trust_target(suite.id, self._selector(suite.subset_from))
        selector = self._selector(self.config.units_subset_from)
        for unit in self.inventory.ids:
            self._trust_target(unit, selector)

    def _trust_target(self, target: str, selector: SelectorEvidence | None) -> None:
        if selector is None:
            return
        if not selector.trusted():
            reason = f"selector {selector.status}: {selector.reason}".rstrip(": ")
            self.obligations.convert(target, ("selected", "outside_selector", "test_cascade"), "uncertain", (reason,))
            return
        if not selector.sees_cascades:
            reason = "selector is blind to cascades"
            self.obligations.convert(target, ("test_cascade", "unit_cascade", "model_cascade"), "uncertain", (reason,))
        if selector.full_run:
            self.obligations.convert(target, ("outside_selector", "test_cascade"), "selector_full", selector.full_run)


class StageApplier:
    """Removes what the current stage defers, and records the row behind every removal."""

    def __init__(self, config: Config, stage: Stage, facts: Facts, evidence: EvidenceSet, shared_changed: bool) -> None:
        self.config = config
        self.stage = stage
        self.facts = facts
        self.evidence = evidence
        self.shared_changed = shared_changed
        self.used_rows: dict[str, DeferRow] = {}

    def unit(self, unit: str, obligations: Obligations) -> dict[str, Any]:
        entry = self._base(unit, obligations)
        if self.stage.everything:
            return {**entry, "verdict": "run", "decisions": [self._everything_decision()]}
        if not obligations.kinds(unit):
            return {"verdict": "unaffected"}
        if unit in self.facts.skips:
            return {**entry, "verdict": "skipped", "reason": self.facts.skips[unit]}
        kept, rows = self._split(UNITS_GROUP, obligations.kinds(unit))
        decisions = sorted(row.id for row in rows)
        if not kept:
            return {**entry, "verdict": "deferred", "later": self._laters(rows), "decisions": decisions}
        return {**entry, "verdict": "run", "decisions": decisions}

    def suite(self, suite: Suite, obligations: Obligations) -> dict[str, Any]:
        entry = self._base(suite.id, obligations)
        full_variants = {variant: {"run": "full"} for variant in suite.variants}
        if self.stage.everything:
            decisions = [self._everything_decision()]
            return {**entry, "verdict": "run", "full": True, "variants": full_variants, "decisions": decisions}
        if not obligations.kinds(suite.id):
            return {"verdict": "unaffected"}
        if suite.id in self.facts.skips:
            return {**entry, "verdict": "skipped", "reason": self.facts.skips[suite.id]}
        kept, rows = self._split(suite.id, obligations.kinds(suite.id))
        decisions = sorted(row.id for row in rows)
        laters = self._laters(rows)
        if not kept:
            return {**entry, "verdict": "deferred", "later": laters, "decisions": decisions}
        if kept - {"selected"}:
            return {**entry, "verdict": "run", "full": True, "variants": full_variants, "decisions": decisions}
        subset = self.evidence.selectors[suite.subset_from].subset if suite.subset_from else {}
        variants: dict[str, Any] = {}
        for variant in suite.variants:
            files = list(subset.get(variant, ()))
            if files:
                variants[variant] = {"run": "subset", "files": files, "rest_later": laters}
            else:
                variants[variant] = {"run": "deferred", "later": laters}
        return {**entry, "verdict": "run", "full": False, "variants": variants, "decisions": decisions}

    def decisions(self) -> dict[str, Any]:
        listed: dict[str, Any] = {}
        for row_id, row in sorted(self.used_rows.items()):
            decision: dict[str, Any] = {"later": row.later, "why": row.why}
            if row.fact is not None:
                decision["fact"] = row.fact
            if row.unless_shared:
                decision["unless_shared"] = True
            listed[row_id] = decision
        if self.stage.everything:
            listed[f"{self.stage.name}.everything"] = {"why": "the stage runs every unit and every variant"}
        return listed

    def _base(self, target: str, obligations: Obligations) -> dict[str, Any]:
        return {"obligations": obligations.listed(target)}

    def _everything_decision(self) -> str:
        return f"{self.stage.name}.everything"

    def _split(self, group: str, kinds: set[str]) -> tuple[set[str], list[DeferRow]]:
        kept: set[str] = set()
        rows: dict[str, DeferRow] = {}
        for kind in kinds:
            row = self.stage.row_removing(group, kind, self.facts.full_pass, self.shared_changed)
            if row is None:
                kept.add(kind)
                continue
            rows[row.id] = row
            self.used_rows[row.id] = row
        return kept, list(rows.values())

    def _laters(self, rows: list[DeferRow]) -> list[str]:
        return sorted({row.later for row in rows})


class Planner:
    def __init__(
        self, config: Config, inventory: Inventory, changes: ChangeSet, evidence: EvidenceSet, facts: Facts
    ) -> None:
        self.config = config
        self.inventory = inventory
        self.changes = changes
        self.evidence = evidence
        self.facts = facts

    def plan(self) -> dict[str, Any]:
        try:
            stage = self.config.stage(self.facts.stage)
        except ConfigError as error:
            raise InputError(f"facts name stage {self.facts.stage!r}, which the config does not define") from error
        for target in self.facts.skips:
            if target not in self.inventory.ids and target not in [suite.id for suite in self.config.suites]:
                raise InputError(f"facts skip {target!r}, which is no unit or suite")
        builder = ObligationBuilder(self.config, self.inventory, self.changes, self.evidence)
        obligations = builder.build()
        started = stage.everything or bool(builder.admitted)
        applier = StageApplier(self.config, stage, self.facts, self.evidence, builder.shared_changed)
        targets: dict[str, Any] = {}
        for unit in self.inventory.ids:
            targets[unit] = applier.unit(unit, obligations) if started else {"verdict": "unaffected"}
        for suite in self.config.suites:
            targets[suite.id] = applier.suite(suite, obligations) if started else {"verdict": "unaffected"}
        reached = [unit for unit in self.inventory.ids if obligations.kinds(unit) & set(REACHED_KINDS)]
        return {
            "format": PLAN_FORMAT,
            "stage": stage.name,
            "stage_source": self.facts.stage_source,
            "full_pass": self.facts.full_pass,
            "inputs": {"config": self.config.digest, "facts": self.facts.digest},
            "evidence": self._evidence_summary(builder),
            "admission": {"started": started, "uncertain": builder.unclaimed},
            "reached": reached,
            "targets": targets,
            "decisions": applier.decisions(),
        }

    def _evidence_summary(self, builder: ObligationBuilder) -> dict[str, Any]:
        graph = self.evidence.graph
        summary: dict[str, Any] = {}
        for source in self.config.evidence:
            if source.kind == "graph":
                summary[source.name] = {"present": graph.present, "complete": graph.complete, "reason": graph.reason}
            elif source.kind == "selector":
                selector = self.evidence.selectors[source.name]
                summary[source.name] = {
                    "status": selector.status,
                    "reason": selector.reason,
                    "sees_cascades": selector.sees_cascades,
                    "full_run": list(selector.full_run),
                }
            else:
                reach = self.evidence.reach[source.name]
                summary[source.name] = {
                    "triggered": source.name in builder.triggered,
                    "present": reach.present,
                    "complete": reach.complete,
                    "reason": reach.reason,
                }
        return summary
