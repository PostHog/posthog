from dataclasses import replace
from typing import Any

from postmono.config import KINDS, UNITS_GROUP, Config, ConfigError, DeferRow, RowContext, Stage, Suite
from postmono.globs import GlobSet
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
        self.started = False
        self.unclaimed: list[str] = []
        # The changed paths each placed link path stands for.
        self.link_sources: dict[str, set[str]] = {}
        self.shared_changed = False
        self.triggered: dict[str, list[str]] = {}
        self.importers_walked = False

    def build(self) -> Obligations:
        self.admitted = [file for file in self.changes.files if self.config.admits(file)]
        self.started = any(self.config.starts(file) for file in self.changes.files)
        unit_files: dict[str, list[str]] = {}
        shared_files: list[str] = []
        for file in self.admitted:
            self._place(file, unit_files, shared_files, data_applies=True)
        self._join(unit_files, shared_files)
        self._links(unit_files, shared_files)
        for file in self.unclaimed:
            self.obligations.add_all("uncertain", [file])
        tests_only = self._tests_only(unit_files, shared_files)
        for owner, files in sorted(unit_files.items()):
            self._unit_cascade(owner, files, bool(shared_files), tests_only)
        self._shared(shared_files)
        self._deleted()
        self._reach()
        self._selected()
        self._cascade_selects_nothing()
        self._trust()
        return self.obligations

    def models_changed(self) -> bool:
        """Whether any changed file of the diff, admitted or not, is a model file that `[units] models` names."""
        return any(self._is_model_file(file) for file in self.changes.files)

    def outside_units_changed(self) -> bool:
        """Whether the diff changed a file that belongs to no unit and matches neither `[units] data` nor
        `[units] tests_beside`, admitted or not. Such a file can reach any target by a path no evidence names."""
        for file in self.changes.files:
            if self.inventory.owner_of(file) is not None:
                continue
            if self.config.data.match(file) or self.config.tests_beside.match(file):
                continue
            return True
        return False

    def _is_model_file(self, file: str) -> bool:
        if not self.config.models.match(file):
            return False
        return not (self.config.data.match(file) or self.config.tests_beside.match(file))

    def _place(self, file: str, unit_files: dict[str, list[str]], shared_files: list[str], data_applies: bool) -> None:
        claimed = self._claim_by_rules(file)
        owner = self.inventory.owner_of(file)
        if owner is not None:
            claimed = True
            self.obligations.add(owner, "changed", [file])
            if not (data_applies and self.config.data.match(file)):
                unit_files.setdefault(owner, []).append(file)
        elif self.config.shared.match(file):
            claimed = True
            shared_files.append(file)
        if not claimed:
            self.unclaimed.append(file)

    def _join(self, unit_files: dict[str, list[str]], shared_files: list[str]) -> None:
        """Places each changed `[admit] joins` or `joins_always` file like an admitted one, once another file started
        the plan.

        With a `[shared]` change, the planner this policy replaced reaches units through their declared inputs, the
        selector and the import graph, and runs the unit of a changed file under the paths `[admit] joins_with_shared`
        names, with no cascade. So such a joining file makes its owner `changed`, and any other `joins` file counts for
        nothing. A `joins_always` file is a declared input of that planner, so it is placed with a `[shared]` change too.
        """
        if not self.started:
            return
        for file in self.changes.files:
            if file in self.admitted:
                continue
            always = self.config.joins_always.match(file)
            if not (always or self.config.joins.match(file)):
                continue
            if always or not shared_files:
                self._place(file, unit_files, shared_files, data_applies=True)
                continue
            owner = self.inventory.owner_of(file)
            if owner is not None and self.config.joins_with_shared.match(file):
                self.obligations.add(owner, "changed", [file])

    def _links(self, unit_files: dict[str, list[str]], shared_files: list[str]) -> None:
        """Places each changed path that a tracked link runs through as a change at the link's own path.

        Any changed path counts, an unadmitted one included: the link can run or read it from where the link
        sits. The linked path does not start the plan by itself.
        """
        links = self.evidence.links
        if links is None:
            return
        if not links.present:
            self.obligations.add_all("uncertain", [f"links evidence is unknown: {links.reason}"])
            return
        graph = self.evidence.graph
        for change in links.linked_changes(self.changes.files):
            owner = self.inventory.owner_of(change.path)
            outside_contract = owner in graph.isolated and change.path not in graph.watched.get(owner, ())
            # Only a usable graph can say a link stays outside an isolated unit's contract.
            if owner is not None and graph.usable() and outside_contract:
                # An isolated unit's contract is its watched set. The planner this policy replaced lets a link outside
                # that set run the unit and no more. A watched link is a contract change, which the placement below
                # gives it.
                self.obligations.add(owner, "changed", [change.path])
                continue
            # `data` keeps a file from cascading because only its unit and the [[inputs]] readers read it. That does
            # not hold for the target of a link, which the planner this policy replaced cascades like code.
            self._place(change.path, unit_files, shared_files, data_applies=False)
            self.link_sources.setdefault(change.path, set()).add(change.changed)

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

    def _may_stand_beside_tests(self, unit_file: str) -> bool:
        if self.config.tests.match(unit_file):
            return True
        sources = self.link_sources.get(unit_file, {unit_file})
        return all(self.config.tests_beside.match(source) for source in sources)

    def _tests_only(self, unit_files: dict[str, list[str]], shared_files: list[str]) -> bool:
        """Whether the test files of a non-isolated unit may cascade as tests, which a stage can defer.

        Every changed unit file must be a test file or match `[units] tests_beside`. A link's path is judged by the
        changed files it stands for, because the planner this policy replaced judges the diff's own files and never the
        link's path. A `[shared]` change is a direct edit, which that planner trusts the selector for without judging
        the rest of the diff. Without one, that planner trusts a product cascade only when the diff changed a product
        test, so at least one changed unit file must be a test file. Every other changed file of the diff must then
        also match `[units] data` or `[units] tests_beside`, admitted or not: that planner judges the whole diff, and a
        start-only file such as an owners file still makes it untrusted.
        """
        files = [file for owned in unit_files.values() for file in owned]
        if not all(self._may_stand_beside_tests(file) for file in files):
            return False
        if shared_files:
            return True
        if not any(self.config.tests.match(file) for file in files):
            return False
        for file in self.changes.files:
            if self.inventory.owner_of(file) is not None and self.config.tests.match(file):
                continue
            if self.config.data.match(file) or self.config.tests_beside.match(file):
                continue
            return False
        return True

    def _cascade_kind(self, file: str) -> str:
        return "model_cascade" if self.config.models.match(file) else "unit_cascade"

    def _unit_cascade(self, owner: str, files: list[str], shared_changed: bool, tests_only: bool) -> None:
        graph = self.evidence.graph
        if not graph.usable():
            self.obligations.add_all("uncertain", files)
            return
        code = [file for file in files if not self.config.tests.match(file)]
        importers = graph.importers({owner})
        if owner not in graph.watched and any(graph.covers.match(file) for file in files):
            # A unit the units table leaves out reads as non-isolated. When the producer missed an isolated unit, a
            # changed test file there cascades as a `test_cascade`, which a stage can defer, where its watched list
            # could make it a contract change for the suites too. So every target gets the doubt, as without a graph.
            # `watched` has an entry for every unit the table lists.
            witness = f"{owner} is not in the graph's units table, so nothing says whether it is isolated"
            self.obligations.add_all("uncertain", [witness])
        if owner not in graph.isolated:
            self.importers_walked = True
            # A test file beside code of any other unit, isolated or not, or beside any file `_tests_only` does not
            # let stand beside tests, cascades like code.
            if tests_only:
                self.obligations.add_all("test_cascade", files, skip=owner)
            else:
                for file in files:
                    self.obligations.add_all(self._cascade_kind(file), [file], skip=owner)
            for importer in importers:
                self.obligations.add(importer, "dependent", files)
            return
        watched = graph.watched.get(owner, frozenset())
        # The watched set comes from the head tree, so it cannot name a deleted file. Every deleted file of the unit,
        # a test file included, counts as a contract change, which is what turbo-discover.js does for a product. A
        # watched test file counts too: turbo-discover.js counts any changed file in the watched set, tests included.
        contract = [
            file
            for file in files
            if file in self.changes.deleted or file in watched or (file in code and not graph.covers.match(file))
        ]
        for file in contract:
            for suite_id in self.suite_ids:
                self.obligations.add(suite_id, self._cascade_kind(file), [file])
        # With a [shared] file in the diff, the planner this policy replaced walks the importers of every unit whose
        # declared inputs changed, isolated or not. The walk here starts from any changed unit file, so for a file that
        # planner did not count as an input, such as a snapshot, it runs more. Skipping the walk for either kind of file
        # narrows the plan, and that narrowing needs its own decision.
        reached = files if shared_changed else contract
        if not reached:
            return
        self.importers_walked = True
        for importer, hops in importers.items():
            self.obligations.add(importer, "dependent" if hops == 1 else "transitive_dependent", reached)

    def _deleted(self) -> None:
        """Makes every unit `uncertain` when the plan walks importers and the diff deleted a file under a unit.

        The graph describes the head tree, where a deleted module has no importer edges left. A unit that imported
        only that module looks unaffected, yet its tests are the ones that fail on the missing import. This holds for
        a deleted file that `[admit]` leaves out or that counts for nothing beside a `[shared]` change, because
        admitted code can import it. So every deleted file under a unit directory counts, placed or not, the
        directory of a deleted unit included. A plan that walks no importers asks nothing of them, so a deletion
        widens nothing there. Only the unit importers are unknown, so the suites keep the obligations the change
        gives them.
        """
        graph = self.evidence.graph
        if not (self.importers_walked and graph.usable()):
            return
        under_unit = GlobSet([f"{pattern}/**" for pattern in self.config.unit_globs])
        deleted = sorted(file for file in self.changes.deleted if under_unit.match(file) and graph.covers.match(file))
        if not deleted:
            return
        witnesses = [f"{file} is deleted, so no import edge names its importers" for file in deleted]
        for unit in self.inventory.ids:
            self.obligations.add(unit, "uncertain", witnesses)

    def _empty_selection_expected(self, suite: Suite, selector: SelectorEvidence) -> bool:
        """Whether the suite's `empty_ok` files explain an empty selection for the whole diff.

        The selector follows imports out of an `empty_ok` file to find the tests that reach it. A deleted file has no
        imports left to follow, and a selector blind to cascades followed none. Every other changed file, admitted or
        not, must belong to a unit or match `empty_ok_beside` without being admitted: any other file can need a test
        that the empty answer left out. A start-only file is not enough either: one such as owners.yaml still makes
        the planner this policy replaced fall back to its full run.
        """
        if not selector.sees_cascades:
            return False
        for file in self.changes.files:
            if suite.empty_ok.match(file):
                if file in self.changes.deleted:
                    return False
                continue
            if self.inventory.owner_of(file) is not None:
                continue
            if suite.empty_ok_beside.match(file) and not self.config.admits(file):
                continue
            return False
        return True

    def _shared(self, files: list[str]) -> None:
        if not files:
            return
        self.shared_changed = True
        # The planner this policy replaced walks the importers of every unit a [shared] diff reached, even when it
        # reached none, so a deleted file widens that walk too (`_deleted`).
        self.importers_walked = True
        for unit in self.inventory.ids:
            self.obligations.add(unit, "outside_selector", files)
        graph = self.evidence.graph
        if not graph.usable():
            # The planner this policy replaced narrows a [shared] diff's units to the ones its import graph reaches, and
            # keeps every unit when that graph is unavailable. So without a usable graph no unit may defer here either.
            witness = f"no usable graph names the units a [shared] change reaches: {graph.reason}"
            for unit in self.inventory.ids:
                self.obligations.add(unit, "uncertain", [witness])
        for suite in self.config.suites:
            self.obligations.add(suite.id, "outside_selector", files)
            selector = self._selector(suite.subset_from)
            # A selector shared by several suites can select tests for another suite's variants only, which still
            # leaves this suite with an empty selection.
            if selector is None or not selector.trusted() or selector.files(suite.variants):
                continue
            if self._empty_selection_expected(suite, selector):
                continue
            # A shared change that selects no test means the selector had no rule for it. Its answer then says
            # nothing about the units either, so the doubt widens every target, not only the suite.
            self.obligations.add_all("uncertain", [f"{file} selects no test" for file in files])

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
            if selector is None or not selector.trusted():
                continue
            files = selector.files(suite.variants)
            if files and self.obligations.kinds(suite.id) & set(NARROWABLE_KINDS):
                self.obligations.add(suite.id, "selected", files)
        selector = self._selector(self.config.units_subset_from)
        if selector is None or not selector.trusted():
            return
        for unit in sorted(selector.units & set(self.inventory.ids)):
            if self.obligations.kinds(unit) & set(NARROWABLE_KINDS):
                self.obligations.add(unit, "selected", [f"{self.config.units_subset_from} names {unit}"])

    def _cascade_selects_nothing(self) -> None:
        """Turns every `unit_cascade` into `uncertain` when a trusted selector selects no test in the `subset_needs`
        variants of a suite the cascade reaches.

        A stage that defers `unit_cascade` lets the selector's subset stand in for the cascade. An empty subset says
        nothing about the cascade: the selector can answer `ok` without having followed any import, for example when
        no changed file is one it reads. The planner this policy replaced falls back to its full run then.
        """
        for suite in self.config.suites:
            if "unit_cascade" not in self.obligations.kinds(suite.id):
                continue
            selector = self._selector(suite.subset_from)
            if selector is None or not selector.trusted() or selector.files(suite.subset_needs):
                continue
            reason = (
                f"{suite.subset_from} selects no {suite.id} test in {', '.join(suite.subset_needs)} for a unit cascade"
            )
            for target in self.obligations.targets:
                self.obligations.convert(target, ("unit_cascade",), "uncertain", (reason,))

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
            # The selector this policy replaced keeps a missing or failed selection full even after a full pass, so no
            # cascade may stay waivable here.
            self.obligations.convert(target, ("selected", *NARROWABLE_KINDS), "uncertain", (reason,))
            return
        if not selector.sees_cascades:
            reason = "selector is blind to cascades"
            self.obligations.convert(target, ("test_cascade", "unit_cascade", "model_cascade"), "uncertain", (reason,))
        if selector.full_run:
            # A stage can defer `unit_cascade` so that the subset stands in for the cascade. A full-run request says the
            # subset cannot, so the target also gets `selector_full`, which only a row for that kind waives. The
            # `unit_cascade` stays, so a stage that keeps the cascade still runs it after a full pass.
            if "unit_cascade" in self.obligations.kinds(target):
                self.obligations.add(target, "selector_full", selector.full_run)
            self.obligations.convert(target, ("outside_selector", "test_cascade"), "selector_full", selector.full_run)


class StageApplier:
    """Removes what the current stage defers, and records the row behind every removal."""

    def __init__(
        self,
        config: Config,
        stage: Stage,
        facts: Facts,
        evidence: EvidenceSet,
        context: RowContext,
    ) -> None:
        self.config = config
        self.stage = stage
        self.facts = facts
        self.evidence = evidence
        self.context = context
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
            if row.unless_triggered:
                decision["unless_triggered"] = list(row.unless_triggered)
            if row.unless_models:
                decision["unless_models"] = True
            if row.unless_outside_units:
                decision["unless_outside_units"] = True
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
            row = self.stage.row_removing(group, kind, self.context)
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

    def _bound_to_inventory(self, evidence: EvidenceSet) -> EvidenceSet:
        """Reads evidence that names a unit with no directory as unknown.

        The planner matches evidence to units by name, so a name that is no unit is dropped. A graph that names such a
        unit is the graph of another tree, or of a typo'd unit whose real edges are missing. A selector that names one
        could have meant a unit it left out. Either way the evidence cannot narrow the plan.
        """
        known = set(self.inventory.ids)
        graph = evidence.graph
        named = {*graph.watched, *graph.imports, *(unit for imported in graph.imports.values() for unit in imported)}
        unknown = sorted(named - known)
        if unknown and graph.usable():
            reason = f"the graph names {', '.join(unknown)}, which is no unit directory"
            graph = replace(graph, complete=False, reason=reason)
        selectors: dict[str, SelectorEvidence] = {}
        for name, selector in evidence.selectors.items():
            unknown = sorted(selector.units - known)
            if unknown and selector.trusted():
                reason = f"{name} names {', '.join(unknown)}, which is no unit directory"
                selector = replace(selector, status="failed", reason=reason, sees_cascades=False)
            selectors[name] = selector
        return replace(evidence, graph=graph, selectors=selectors)

    def plan(self) -> dict[str, Any]:
        self.evidence = self._bound_to_inventory(self.evidence)
        try:
            stage = self.config.stage(self.facts.stage)
        except ConfigError as error:
            raise InputError(f"facts name stage {self.facts.stage!r}, which the config does not define") from error
        for target in self.facts.skips:
            if target not in self.inventory.ids and target not in [suite.id for suite in self.config.suites]:
                raise InputError(f"facts skip {target!r}, which is no unit or suite")
        builder = ObligationBuilder(self.config, self.inventory, self.changes, self.evidence)
        obligations = builder.build()
        started = stage.everything or builder.started
        context = RowContext(
            full_pass=self.facts.full_pass,
            shared_changed=builder.shared_changed,
            triggered=frozenset(builder.triggered),
            models_changed=builder.models_changed(),
            outside_units_changed=builder.outside_units_changed(),
        )
        applier = StageApplier(self.config, stage, self.facts, self.evidence, context)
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
            elif source.kind == "links":
                links = self.evidence.links
                summary[source.name] = {"present": links.present, "reason": links.reason} if links else {}
            else:
                reach = self.evidence.reach[source.name]
                summary[source.name] = {
                    "triggered": source.name in builder.triggered,
                    "present": reach.present,
                    "complete": reach.complete,
                    "reason": reach.reason,
                }
        for source in self.config.evidence:
            digest = self.evidence.digests.get(source.file)
            if digest is not None:
                summary[source.name]["sha256"] = digest
        return summary
