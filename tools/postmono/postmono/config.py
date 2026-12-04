import hashlib
import tomllib
import itertools
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from postmono.globs import GlobOverlap, GlobSet, is_literal
from postmono.paths import is_plain_name, is_repo_path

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
TOP_LEVEL_KEYS = ("admit", "units", "suites", "shared", "run_all", "inputs", "evidence", "stages")
ADMIT_KEYS = ("paths", "start_only", "runtime", "joins", "joins_always", "joins_with_shared")
UNITS_KEYS = ("glob", "tests", "models", "data", "tests_beside", "subset_from")
SUITE_KEYS = ("variants", "subset_from", "empty_ok", "empty_ok_beside", "subset_needs")
PATHS_KEYS = ("paths",)
INPUT_KEYS = ("path", "units")
EVIDENCE_KEYS = ("kind", "file", "triggers")
STAGE_KEYS = ("name", "defer", "after_full_pass", "everything")
ROW_KEYS = (
    "groups",
    "kinds",
    "later",
    "why",
    "unless_shared",
    "unless_triggered",
    "unless_models",
    "unless_outside_units",
)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class RowContext:
    """What a row's conditions read: the facts and the shape of the diff."""

    full_pass: bool
    shared_changed: bool
    triggered: frozenset[str]
    models_changed: bool
    outside_units_changed: bool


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
    unless_models: bool
    unless_outside_units: bool

    def applies(self, context: RowContext) -> bool:
        if self.fact is not None and not context.full_pass:
            return False
        if self.unless_shared and context.shared_changed:
            return False
        if self.unless_models and context.models_changed:
            return False
        if self.unless_outside_units and context.outside_units_changed:
            return False
        return not set(self.unless_triggered) & context.triggered


@dataclass(frozen=True)
class Stage:
    name: str
    rows: tuple[DeferRow, ...]
    everything: bool

    def rows_for(self, group: str, context: RowContext) -> list[DeferRow]:
        return [row for row in self.rows if group in row.groups and row.applies(context)]

    def kinds_listed(self, group: str, skip: DeferRow) -> set[str]:
        listed: set[str] = set()
        for row in self.rows:
            if row is skip or group not in row.groups:
                continue
            listed.update(kind for kind in row.kinds if kind != ALL_OTHER_KINDS)
        return listed

    def row_removing(self, group: str, kind: str, context: RowContext) -> DeferRow | None:
        """The row that defers `kind` for `group` in this stage, or None when the stage keeps it."""
        for row in self.rows_for(group, context):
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
    # A subset with no test in any of these variants counts as empty.
    subset_needs: tuple[str, ...]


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
    """Reads postmono.toml and refuses any policy the planner could not honor.

    A key the reader does not know is refused too. A misspelled key would read as absent, and an absent rule or row
    condition narrows the plan.
    """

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
        self._keys(data, TOP_LEVEL_KEYS, "the config")
        admit = self._table(data, "admit", "[admit]")
        self._keys(admit, ADMIT_KEYS, "[admit]")
        units = self._table(data, "units", "[units]")
        self._keys(units, UNITS_KEYS, "[units]")
        shared = self._table(data, "shared", "[shared]")
        self._keys(shared, PATHS_KEYS, "[shared]")
        run_all = self._table(data, "run_all", "[run_all]")
        self._keys(run_all, PATHS_KEYS, "[run_all]")
        suites = self._table(data, "suites", "[suites]")
        evidence = self._table(data, "evidence", "[evidence]")
        return Config(
            digest=digest,
            admit=GlobSet(self._globs(admit, "paths", "[admit]")),
            start_only=GlobSet(self._globs(admit, "start_only", "[admit]")),
            runtime=GlobSet(self._globs(admit, "runtime", "[admit]")),
            joins=GlobSet(self._globs(admit, "joins", "[admit]")),
            joins_always=GlobSet(self._globs(admit, "joins_always", "[admit]")),
            joins_with_shared=GlobSet(self._globs(admit, "joins_with_shared", "[admit]")),
            unit_globs=self._unit_globs(units),
            tests=GlobSet(self._globs(units, "tests", "[units]")),
            models=GlobSet(self._globs(units, "models", "[units]")),
            data=GlobSet(self._globs(units, "data", "[units]")),
            tests_beside=GlobSet(self._globs(units, "tests_beside", "[units]")),
            units_subset_from=self._optional_name(units, "subset_from", "[units]"),
            suites=tuple(self._suite(suite_id, suites[suite_id]) for suite_id in sorted(suites)),
            shared=GlobSet(self._globs(shared, "paths", "[shared]")),
            run_all=GlobSet(self._globs(run_all, "paths", "[run_all]")),
            inputs=tuple(self._input(table) for table in self._rows(data, "inputs", "[[inputs]]")),
            evidence=tuple(self._evidence(name, evidence[name]) for name in sorted(evidence)),
            stages=tuple(self._stage(table) for table in self._rows(data, "stages", "[[stages]]")),
        )

    def _keys(self, table: dict[str, Any], known: tuple[str, ...], where: str) -> None:
        unknown = sorted(set(table) - set(known))
        if unknown:
            raise ConfigError(f"{where} has unknown keys {', '.join(unknown)}")

    def _table(self, data: dict[str, Any], key: str, where: str) -> dict[str, Any]:
        table = data.get(key, {})
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        return table

    def _rows(self, data: dict[str, Any], key: str, where: str) -> list[dict[str, Any]]:
        rows = data.get(key, [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ConfigError(f"{where} must be an array of tables")
        return rows

    def _strings(self, table: dict[str, Any], key: str, where: str) -> list[str]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ConfigError(f"{where} {key} must be a list of non-empty strings")
        return value

    def _globs(self, table: dict[str, Any], key: str, where: str) -> list[str]:
        """A list of path globs. Each one, less a leading `!`, must stay inside the repo and be spelled as git spells
        a path, so that it can match a changed file."""
        patterns = self._strings(table, key, where)
        for pattern in patterns:
            if not is_repo_path(pattern.removeprefix("!")):
                raise ConfigError(f"{where} {key} names {pattern!r}, which is no relative path inside the repo")
        return patterns

    def _optional_name(self, table: dict[str, Any], key: str, where: str) -> str | None:
        value = table.get(key)
        if value is not None and not (isinstance(value, str) and value):
            raise ConfigError(f"{where} {key} must be a non-empty string")
        return value

    def _flag(self, table: dict[str, Any], key: str, where: str) -> bool:
        value = table.get(key, False)
        if not isinstance(value, bool):
            raise ConfigError(f"{where} {key} must be true or false")
        return value

    def _unit_globs(self, units: dict[str, Any]) -> tuple[str, ...]:
        # Inventory.scan globs these from --root, so a pattern that left the repo would name directories outside it.
        if isinstance(units.get("glob"), str):
            units = {**units, "glob": [units["glob"]]}
        patterns = self._globs(units, "glob", "[units]")
        if not patterns:
            raise ConfigError("[units] glob names no unit directories")
        excludes = [pattern for pattern in patterns if pattern.startswith("!")]
        if excludes:
            raise ConfigError(f"[units] glob cannot exclude, but names {', '.join(excludes)}")
        return tuple(patterns)

    def _suite(self, suite_id: str, table: Any) -> Suite:
        where = f"suite {suite_id!r}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        self._keys(table, SUITE_KEYS, where)
        variants = self._strings(table, "variants", where)
        if not variants:
            raise ConfigError(f"{where} has no variants")
        subset_needs = self._strings(table, "subset_needs", where) if "subset_needs" in table else variants
        if not subset_needs:
            raise ConfigError(f"{where} subset_needs names no variant")
        undeclared = sorted(set(subset_needs) - set(variants))
        if undeclared:
            raise ConfigError(f"{where} subset_needs names {', '.join(undeclared)}, which is no variant of the suite")
        return Suite(
            id=suite_id,
            variants=tuple(variants),
            subset_from=self._optional_name(table, "subset_from", where),
            empty_ok=GlobSet(self._globs(table, "empty_ok", where)),
            empty_ok_beside=GlobSet(self._globs(table, "empty_ok_beside", where)),
            subset_needs=tuple(subset_needs),
        )

    def _input(self, table: dict[str, Any]) -> InputRule:
        self._keys(table, INPUT_KEYS, "an [[inputs]] row")
        path = table.get("path")
        if not isinstance(path, str):
            raise ConfigError("an [[inputs]] row needs a path")
        where = f"[[inputs]] {path!r}"
        paths = self._globs({"path": [path]}, "path", where)
        units = self._strings(table, "units", where)
        if not units:
            raise ConfigError(f"{where} names no units")
        return InputRule(path=path, paths=GlobSet(paths), units=tuple(units))

    def _evidence(self, name: str, table: Any) -> EvidenceSource:
        where = f"evidence {name!r}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        self._keys(table, EVIDENCE_KEYS, where)
        kind = table.get("kind")
        if kind not in EVIDENCE_KINDS:
            raise ConfigError(f"{where} has kind {kind!r}, expected one of {', '.join(EVIDENCE_KINDS)}")
        file = table.get("file")
        if not isinstance(file, str):
            raise ConfigError(f"{where} needs a file")
        # The file is read from the evidence directory, and a path could leave it for a place a change controls.
        if not is_plain_name(file):
            raise ConfigError(f"{where} file {file!r} is not a plain file name")
        triggers = self._globs(table, "triggers", where)
        if kind == "reach" and not triggers:
            raise ConfigError(f"reach {where} needs triggers")
        return EvidenceSource(name=name, file=file, kind=kind, triggers=GlobSet(triggers))

    def _stage(self, table: dict[str, Any]) -> Stage:
        name = table.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError("a [[stages]] row needs a name")
        self._keys(table, STAGE_KEYS, f"stage {name!r}")
        defer = self._rows(table, "defer", f"stage {name!r} defer")
        after_full_pass = self._rows(table, "after_full_pass", f"stage {name!r} after_full_pass")
        rows = [self._row(name, f"{name}.defer[{index}]", row, None) for index, row in enumerate(defer)]
        rows += [
            self._row(name, f"{name}.after_full_pass[{index}]", row, FULL_PASS_FACT)
            for index, row in enumerate(after_full_pass)
        ]
        return Stage(name=name, rows=tuple(rows), everything=self._flag(table, "everything", f"stage {name!r}"))

    def _row(self, stage: str, row_id: str, table: dict[str, Any], fact: str | None) -> DeferRow:
        self._keys(table, ROW_KEYS, row_id)
        later = table.get("later")
        if not isinstance(later, str):
            raise ConfigError(f"{row_id} needs a later stage")
        why = table.get("why", "")
        if not isinstance(why, str):
            raise ConfigError(f"{row_id} why must be a string")
        return DeferRow(
            id=row_id,
            stage=stage,
            groups=tuple(self._strings(table, "groups", row_id)),
            kinds=tuple(self._strings(table, "kinds", row_id)),
            later=later,
            why=why,
            fact=fact,
            unless_shared=self._flag(table, "unless_shared", row_id),
            unless_triggered=tuple(self._strings(table, "unless_triggered", row_id)),
            unless_models=self._flag(table, "unless_models", row_id),
            unless_outside_units=self._flag(table, "unless_outside_units", row_id),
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
        flags = (False, True)
        # `unless_models` and `unless_outside_units` can only stop a row, so a diff with neither is where a later row
        # applies most. The other conditions still take both values, since a fact row applies only after a full pass.
        contexts = [
            RowContext(full_pass, shared_changed, triggered, models_changed=False, outside_units_changed=False)
            for full_pass, shared_changed, triggered in itertools.product(flags, flags, (frozenset(), every_trigger))
        ]
        for group in row.groups:
            for kind in self._row_kinds(stage, row, group):
                for context in contexts:
                    blocker = later.row_removing(group, kind, context)
                    if blocker is not None:
                        raise ConfigError(
                            f"{row.id} defers {kind} for {group} to {later.name!r}, but {blocker.id} defers it again"
                        )

    def _row_kinds(self, stage: Stage, row: DeferRow, group: str) -> list[str]:
        if ALL_OTHER_KINDS not in row.kinds:
            return list(row.kinds)
        listed = stage.kinds_listed(group, skip=row)
        return [kind for kind in KINDS if kind not in listed]
