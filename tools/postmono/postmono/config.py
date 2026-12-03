import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from postmono.globs import GlobOverlap, GlobSet, is_literal

KINDS = (
    "changed",
    "dependent",
    "transitive_dependent",
    "selected",
    "outside_selector",
    "test_cascade",
    "unit_cascade",
    "model_cascade",
    "selector_full",
    "run_all",
    "reach",
    "input",
    "uncertain",
)
ALL_OTHER_KINDS = "*"
UNITS_GROUP = "units"
EVIDENCE_KINDS = ("graph", "selector", "reach", "links")
FULL_PASS_FACT = "full_pass"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class DeferRow:
    id: str
    stage: str
    groups: tuple[str, ...]
    kinds: tuple[str, ...]
    later: str
    why: str
    fact: str | None
    unless_shared: bool
    unless_triggered: tuple[str, ...]

    def applies(self, full_pass: bool, shared_changed: bool, triggered: frozenset[str]) -> bool:
        if self.fact is not None and not full_pass:
            return False
        if self.unless_shared and shared_changed:
            return False
        return not set(self.unless_triggered) & triggered


@dataclass(frozen=True)
class Stage:
    name: str
    rows: tuple[DeferRow, ...]
    everything: bool

    def rows_for(self, group: str, full_pass: bool, shared_changed: bool, triggered: frozenset[str]) -> list[DeferRow]:
        return [row for row in self.rows if group in row.groups and row.applies(full_pass, shared_changed, triggered)]

    def kinds_listed(self, group: str, skip: DeferRow) -> set[str]:
        listed: set[str] = set()
        for row in self.rows:
            if row is skip or group not in row.groups:
                continue
            listed.update(kind for kind in row.kinds if kind != ALL_OTHER_KINDS)
        return listed

    def row_removing(
        self, group: str, kind: str, full_pass: bool, shared_changed: bool, triggered: frozenset[str]
    ) -> DeferRow | None:
        """The row that defers `kind` for `group` in this stage, or None when the stage keeps it."""
        for row in self.rows_for(group, full_pass, shared_changed, triggered):
            if kind in row.kinds:
                return row
            if ALL_OTHER_KINDS in row.kinds and kind not in self.kinds_listed(group, skip=row):
                return row
        return None


@dataclass(frozen=True)
class Suite:
    id: str
    variants: tuple[str, ...]
    subset_from: str | None
    empty_ok: GlobSet
    empty_ok_beside: GlobSet


@dataclass(frozen=True)
class InputRule:
    path: str
    paths: GlobSet
    units: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceSource:
    name: str
    file: str
    kind: str
    triggers: GlobSet


@dataclass(frozen=True)
class Config:
    digest: str
    admit: GlobSet
    start_only: GlobSet
    runtime: GlobSet
    joins: GlobSet
    joins_always: GlobSet
    joins_with_shared: GlobSet
    unit_globs: tuple[str, ...]
    tests: GlobSet
    models: GlobSet
    data: GlobSet
    tests_beside: GlobSet
    units_subset_from: str | None
    suites: tuple[Suite, ...]
    shared: GlobSet
    run_all: GlobSet
    inputs: tuple[InputRule, ...]
    evidence: tuple[EvidenceSource, ...]
    stages: tuple[Stage, ...]

    def stage(self, name: str) -> Stage:
        for stage in self.stages:
            if stage.name == name:
                return stage
        raise ConfigError(f"unknown stage {name!r}")

    def stage_names(self) -> list[str]:
        return [stage.name for stage in self.stages]

    def groups(self) -> list[str]:
        return [UNITS_GROUP, *(suite.id for suite in self.suites)]

    def evidence_of_kind(self, kind: str) -> list[EvidenceSource]:
        return [source for source in self.evidence if source.kind == kind]

    def starts(self, file: str) -> bool:
        return self.runtime.match(file) or self.admit.match(file)

    def admits(self, file: str) -> bool:
        if self.runtime.match(file):
            return True
        return self.admit.match(file) and not self.start_only.match(file)

    def may_admit(self, pattern: str) -> bool:
        """Whether some path the pattern matches is admitted. A glob only has to overlap an admitting glob."""
        if is_literal(pattern):
            return self.admits(pattern)
        admitting = [*self.admit.include, *self.runtime.include]
        return any(GlobOverlap(pattern, include).exists() for include in admitting)


class ConfigReader:
    """Reads postmono.toml and refuses any policy the planner could not honor."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> Config:
        try:
            raw = self.path.read_bytes()
        except OSError as error:
            raise ConfigError(f"cannot read {self.path}: {error}") from error
        try:
            data = tomllib.loads(raw.decode())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise ConfigError(f"{self.path} is not valid TOML: {error}") from error
        config = self._build(data, "sha256:" + hashlib.sha256(raw).hexdigest())
        ConfigChecker(config).check()
        return config

    def _build(self, data: dict[str, Any], digest: str) -> Config:
        admit = self._table(data, "admit")
        units = self._table(data, "units")
        unit_globs = units.get("glob", [])
        if isinstance(unit_globs, str):
            unit_globs = [unit_globs]
        if not unit_globs:
            raise ConfigError("[units] glob names no unit directories")
        return Config(
            digest=digest,
            admit=GlobSet(self._strings(admit, "paths")),
            start_only=GlobSet(self._strings(admit, "start_only")),
            runtime=GlobSet(self._strings(admit, "runtime")),
            joins=GlobSet(self._strings(admit, "joins")),
            joins_always=GlobSet(self._strings(admit, "joins_always")),
            joins_with_shared=GlobSet(self._strings(admit, "joins_with_shared")),
            unit_globs=tuple(unit_globs),
            tests=GlobSet(self._strings(units, "tests")),
            models=GlobSet(self._strings(units, "models")),
            data=GlobSet(self._strings(units, "data")),
            tests_beside=GlobSet(self._strings(units, "tests_beside")),
            units_subset_from=units.get("subset_from"),
            suites=tuple(self._suite(suite_id, table) for suite_id, table in sorted(data.get("suites", {}).items())),
            shared=GlobSet(self._strings(self._table(data, "shared"), "paths")),
            run_all=GlobSet(self._strings(self._table(data, "run_all"), "paths")),
            inputs=tuple(self._input(table) for table in data.get("inputs", [])),
            evidence=tuple(self._evidence(name, table) for name, table in sorted(data.get("evidence", {}).items())),
            stages=tuple(self._stage(table) for table in data.get("stages", [])),
        )

    def _table(self, data: dict[str, Any], name: str) -> dict[str, Any]:
        table = data.get(name, {})
        if not isinstance(table, dict):
            raise ConfigError(f"[{name}] must be a table")
        return table

    def _strings(self, table: dict[str, Any], key: str) -> list[str]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{key} must be a list of strings")
        return value

    def _suite(self, suite_id: str, table: dict[str, Any]) -> Suite:
        variants = self._strings(table, "variants")
        if not variants:
            raise ConfigError(f"suite {suite_id!r} has no variants")
        return Suite(
            id=suite_id,
            variants=tuple(variants),
            subset_from=table.get("subset_from"),
            empty_ok=GlobSet(self._strings(table, "empty_ok")),
            empty_ok_beside=GlobSet(self._strings(table, "empty_ok_beside")),
        )

    def _input(self, table: dict[str, Any]) -> InputRule:
        path = table.get("path")
        if not isinstance(path, str):
            raise ConfigError("an [[inputs]] row needs a path")
        units = self._strings(table, "units")
        if not units:
            raise ConfigError(f"[[inputs]] {path!r} names no units")
        return InputRule(path=path, paths=GlobSet([path]), units=tuple(units))

    def _evidence(self, name: str, table: dict[str, Any]) -> EvidenceSource:
        kind = table.get("kind")
        if kind not in EVIDENCE_KINDS:
            raise ConfigError(f"evidence {name!r} has kind {kind!r}, expected one of {', '.join(EVIDENCE_KINDS)}")
        file = table.get("file")
        if not isinstance(file, str):
            raise ConfigError(f"evidence {name!r} needs a file")
        # The file is read from the evidence directory, and a path could leave it for a place a change controls.
        if file in ("", ".", "..") or "/" in file or "\\" in file:
            raise ConfigError(f"evidence {name!r} file {file!r} is not a plain file name")
        triggers = self._strings(table, "triggers")
        if kind == "reach" and not triggers:
            raise ConfigError(f"reach evidence {name!r} needs triggers")
        return EvidenceSource(name=name, file=file, kind=kind, triggers=GlobSet(triggers))

    def _stage(self, table: dict[str, Any]) -> Stage:
        name = table.get("name")
        if not isinstance(name, str):
            raise ConfigError("a [[stages]] row needs a name")
        rows = [
            self._row(name, f"{name}.defer[{index}]", row, None) for index, row in enumerate(table.get("defer", []))
        ]
        rows += [
            self._row(name, f"{name}.after_full_pass[{index}]", row, FULL_PASS_FACT)
            for index, row in enumerate(table.get("after_full_pass", []))
        ]
        return Stage(name=name, rows=tuple(rows), everything=bool(table.get("everything", False)))

    def _row(self, stage: str, row_id: str, table: dict[str, Any], fact: str | None) -> DeferRow:
        later = table.get("later")
        if not isinstance(later, str):
            raise ConfigError(f"{row_id} needs a later stage")
        unless_shared = table.get("unless_shared", False)
        if not isinstance(unless_shared, bool):
            raise ConfigError(f"{row_id} unless_shared must be true or false")
        return DeferRow(
            id=row_id,
            stage=stage,
            groups=tuple(self._strings(table, "groups")),
            kinds=tuple(self._strings(table, "kinds")),
            later=later,
            why=table.get("why", ""),
            fact=fact,
            unless_shared=unless_shared,
            unless_triggered=tuple(self._strings(table, "unless_triggered")),
        )


class ConfigChecker:
    """Proves every deferral lands in a stage that runs what it deferred."""

    def __init__(self, config: Config) -> None:
        self.config = config

    def check(self) -> None:
        self._check_evidence()
        self._check_suites()
        self._check_admitted()
        self._check_stage_names()
        for stage in self.config.stages:
            self._check_stage(stage)

    def check_units(self, unit_ids: list[str]) -> None:
        """Refuses an [[inputs]] row whose units have no directory. Needs the repo, so `check --root` runs it."""
        for rule in self.config.inputs:
            missing = sorted(set(rule.units) - set(unit_ids))
            if missing:
                raise ConfigError(f"[[inputs]] {rule.path!r} names {', '.join(missing)}, which is no unit directory")

    def _check_evidence(self) -> None:
        if len(self.config.evidence_of_kind("graph")) > 1:
            raise ConfigError("only one graph evidence source is allowed")
        if len(self.config.evidence_of_kind("links")) > 1:
            raise ConfigError("only one links evidence source is allowed")

    def _check_suites(self) -> None:
        selectors = {source.name for source in self.config.evidence_of_kind("selector")}
        if self.config.units_subset_from is not None and self.config.units_subset_from not in selectors:
            raise ConfigError(f"[units] take their subset from {self.config.units_subset_from!r}, no selector evidence")
        for suite in self.config.suites:
            if suite.id == UNITS_GROUP:
                raise ConfigError(f"a suite cannot be named {UNITS_GROUP!r}")
            if suite.subset_from is not None and suite.subset_from not in selectors:
                raise ConfigError(
                    f"suite {suite.id!r} takes its subset from {suite.subset_from!r}, no selector evidence"
                )

    def _check_admitted(self) -> None:
        """A rule only sees admitted files, so a path admission never lets through is a rule that never fires."""
        named = [("[run_all]", pattern) for pattern in self.config.run_all.include]
        named += [("[[inputs]]", pattern) for rule in self.config.inputs for pattern in rule.paths.include]
        named += [
            (f"evidence {source.name!r} triggers", pattern)
            for source in self.config.evidence
            for pattern in source.triggers.include
        ]
        for where, pattern in named:
            if not self.config.may_admit(pattern):
                raise ConfigError(f"{where} names {pattern!r}, which [admit] never admits")

    def _check_stage_names(self) -> None:
        names = self.config.stage_names()
        if not names:
            raise ConfigError("the config defines no stages")
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ConfigError(f"stages defined twice: {', '.join(duplicates)}")

    def _reach_names(self) -> list[str]:
        return [source.name for source in self.config.evidence_of_kind("reach")]

    def _check_stage(self, stage: Stage) -> None:
        if stage.everything and stage.rows:
            raise ConfigError(f"stage {stage.name!r} runs everything, so it cannot defer")
        groups = set(self.config.groups())
        for row in stage.rows:
            unknown_groups = sorted(set(row.groups) - groups)
            if not row.groups or unknown_groups:
                raise ConfigError(f"{row.id} names unknown groups {unknown_groups or '(none)'}")
            unknown_kinds = sorted(set(row.kinds) - set(KINDS) - {ALL_OTHER_KINDS})
            if not row.kinds or unknown_kinds:
                raise ConfigError(f"{row.id} names unknown kinds {unknown_kinds or '(none)'}")
            if ALL_OTHER_KINDS in row.kinds and len(row.kinds) > 1:
                raise ConfigError(f"{row.id} mixes {ALL_OTHER_KINDS!r} with named kinds")
            if row.later not in self.config.stage_names():
                raise ConfigError(f"{row.id} defers to unknown stage {row.later!r}")
            if row.later == stage.name:
                raise ConfigError(f"{row.id} defers to its own stage")
            unknown_sources = sorted(set(row.unless_triggered) - set(self._reach_names()))
            if unknown_sources:
                raise ConfigError(f"{row.id} unless_triggered names {', '.join(unknown_sources)}, no reach evidence")
            self._check_later_runs(stage, row)

    def _check_later_runs(self, stage: Stage, row: DeferRow) -> None:
        later = self.config.stage(row.later)
        every_trigger = frozenset(self._reach_names())
        for group in row.groups:
            for kind in self._row_kinds(stage, row, group):
                for full_pass in (False, True):
                    for shared_changed in (False, True):
                        for triggered in (frozenset(), every_trigger):
                            blocker = later.row_removing(group, kind, full_pass, shared_changed, triggered)
                            if blocker is not None:
                                raise ConfigError(
                                    f"{row.id} defers {kind} for {group} to {later.name!r}, "
                                    f"but {blocker.id} defers it again"
                                )

    def _row_kinds(self, stage: Stage, row: DeferRow, group: str) -> list[str]:
        if ALL_OTHER_KINDS not in row.kinds:
            return list(row.kinds)
        listed = stage.kinds_listed(group, skip=row)
        return [kind for kind in KINDS if kind not in listed]
