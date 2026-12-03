import json
import hashlib
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from postmono.config import Config, ConfigError
from postmono.globs import GlobSet
from postmono.paths import is_repo_path

C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
# The statuses `git diff --name-status --no-renames` gives for two commits. R and C lines carry two paths, U, X and B
# need a merge, a git bug or -B, so a line with any other status was not written by that command.
DIFF_STATUSES = ("A", "M", "D", "T")


class InputError(Exception):
    """An input the planner cannot read. The caller writes no plan, and CI falls back to its full run."""


@dataclass(frozen=True)
class ChangeSet:
    files: tuple[str, ...]
    deleted: frozenset[str]


class ChangeReader:
    """Reads `git diff --name-status --no-renames`: a rename counts as a deletion plus an addition.

    A diff file holds git's text output, where unusual names come quoted. `from_git` reads `-z` output, which never
    quotes a name.
    """

    def from_git(self, root: Path, base: str, head: str) -> ChangeSet:
        command = ["git", "diff", "--name-status", "--no-renames", "-z", base, head]
        try:
            # Read as bytes: text mode would turn a carriage return in a path into a line feed.
            output = subprocess.run(command, cwd=root, capture_output=True, check=True).stdout.decode("utf-8")
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            # A ValueError is a path that is not UTF-8.
            raise InputError(f"cannot diff {base}..{head}: {error}") from error
        fields = [item for item in output.split("\0") if item]
        if len(fields) % 2 != 0:
            raise InputError("git diff output has a status without a path")
        return self._build(list(zip(fields[0::2], fields[1::2])))

    def _unquote(self, file: str) -> str:
        """Decodes a path the way git quotes it without `-z`: a name with a control character, a quote, a backslash or
        a non-ASCII byte comes in double quotes, with C escapes and three-digit octal bytes of its UTF-8 encoding.

        A quoted name that does not decode raises InputError. Read as written, it would match no glob and run nothing.
        """
        if not file.startswith('"'):
            return file
        if len(file) < 3 or not file.endswith('"'):
            raise InputError(f"diff path {file!r} has no closing quote or no name")
        body = file[1:-1]
        decoded = bytearray()
        index = 0
        while index < len(body):
            char = body[index]
            if char == '"':
                raise InputError(f"diff path {file!r} has an unescaped quote")
            if char != "\\":
                decoded += char.encode()
                index += 1
                continue
            escape = body[index + 1 : index + 2]
            if escape in C_ESCAPES:
                decoded.append(C_ESCAPES[escape])
                index += 2
                continue
            digits = body[index + 1 : index + 4]
            if len(digits) == 3 and all(digit in "01234567" for digit in digits) and int(digits, 8) <= 0xFF:
                decoded.append(int(digits, 8))
                index += 4
                continue
            raise InputError(f"diff path {file!r} has an unknown escape at {body[index : index + 4]!r}")
        try:
            return decoded.decode("utf-8")
        except UnicodeDecodeError as error:
            raise InputError(f"diff path {file!r} is not UTF-8: {error}") from error

    def from_file(self, path: Path) -> ChangeSet:
        try:
            # git escapes every control character inside a quoted name, so "\n" is the only line break. splitlines()
            # would also break on U+0085 and U+2028, which git writes raw with core.quotePath=false.
            lines = path.read_text(encoding="utf-8").split("\n")
        except (OSError, ValueError) as error:
            raise InputError(f"cannot read diff file {path}: {error}") from error
        pairs: list[tuple[str, str]] = []
        for line in lines:
            if not line.strip():
                continue
            status, separator, file = line.partition("\t")
            if not separator or not file:
                raise InputError(f"diff line {line!r} is not '<status>\\t<path>'")
            # git quotes a name with a control character, so a raw one is a line git did not write, such as one
            # ending in the \r of a CRLF file. The tab of a rename line's second path is one too.
            if not file.startswith('"') and any(ord(char) < 32 or ord(char) == 127 for char in file):
                raise InputError(f"diff line {line!r} has more than one path or a control character in its path")
            pairs.append((status, self._unquote(file)))
        return self._build(pairs)

    def _build(self, pairs: list[tuple[str, str]]) -> ChangeSet:
        """Refuses a status or a path that the planner would misread. Read as written, such a path would match no glob
        and run nothing."""
        for status, file in pairs:
            if status not in DIFF_STATUSES:
                raise InputError(f"diff status {status!r} of {file!r} is not one of {', '.join(DIFF_STATUSES)}")
            if not is_repo_path(file):
                raise InputError(f"diff path {file!r} is no relative path inside the repo")
        files = sorted({file for _, file in pairs})
        deleted = frozenset(file for status, file in pairs if status.startswith("D"))
        return ChangeSet(files=tuple(files), deleted=deleted)


@dataclass(frozen=True)
class Revisions:
    """The full SHAs a plan is for. Both are None for a diff file, which names no revision."""

    base: str | None
    head: str | None


class RevisionReader:
    def sha(self, root: Path, revision: str) -> str:
        command = ["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"]
        try:
            return subprocess.run(command, cwd=root, capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError) as error:
            raise InputError(f"cannot resolve {revision}: {error}") from error


@dataclass(frozen=True)
class Facts:
    stage: str
    full_pass: bool
    skips: dict[str, str]
    stage_source: str
    digest: str


class FactsReader:
    def from_file(self, path: Path) -> Facts:
        try:
            raw = path.read_bytes()
            data = json.loads(raw)
        except (OSError, ValueError, RecursionError) as error:
            raise InputError(f"cannot read facts {path}: {error}") from error
        return self._build(data, raw)

    def for_stage(self, stage: str) -> Facts:
        data = {"stage": stage, "full_pass": False, "skips": {}, "stage_source": "--stage"}
        return self._build(data, json.dumps(data, sort_keys=True).encode())

    def _build(self, data: Any, raw: bytes) -> Facts:
        if not isinstance(data, dict):
            raise InputError("facts must be a JSON object")
        stage = data.get("stage")
        full_pass = data.get("full_pass", False)
        skips = data.get("skips", {})
        if not isinstance(stage, str):
            raise InputError("facts name no stage")
        if not isinstance(full_pass, bool):
            raise InputError("facts full_pass must be true or false")
        if not isinstance(skips, dict) or not all(isinstance(value, str) for value in skips.values()):
            raise InputError("facts skips must map a target to its reason")
        return Facts(
            stage=stage,
            full_pass=full_pass,
            skips=dict(skips),
            stage_source=str(data.get("stage_source", "")),
            digest="sha256:" + hashlib.sha256(raw).hexdigest(),
        )


@dataclass(frozen=True)
class Unit:
    id: str
    directory: str


class Inventory:
    """The units of the repo: one directory per unit, named by the [units] globs."""

    def __init__(self, units: list[Unit]) -> None:
        self.units = sorted(units, key=lambda unit: unit.id)
        self.ids = [unit.id for unit in self.units]

    @classmethod
    def scan(cls, root: Path, config: Config) -> "Inventory":
        units: dict[str, Unit] = {}
        suite_ids = {suite.id for suite in config.suites}
        for pattern in config.unit_globs:
            for directory in sorted(root.glob(pattern)):
                if not directory.is_dir():
                    continue
                unit = Unit(id=directory.name, directory=directory.relative_to(root).as_posix())
                if unit.id in units:
                    raise ConfigError(f"two unit directories share the id {unit.id!r}")
                # A plan keys units and suites in one targets table, so the suite's entry would replace the unit's.
                if unit.id in suite_ids:
                    raise ConfigError(f"the unit directory {unit.directory!r} has the id of suite {unit.id!r}")
                units[unit.id] = unit
        return cls(list(units.values()))

    def owner_of(self, file: str) -> str | None:
        for unit in self.units:
            if file.startswith(unit.directory + "/"):
                return unit.id
        return None


@dataclass(frozen=True)
class GraphEvidence:
    """Which units are isolated, which files form each one's contract, and who imports whom."""

    present: bool
    complete: bool
    reason: str
    covers: GlobSet
    isolated: frozenset[str]
    watched: dict[str, frozenset[str]]
    imports: dict[str, frozenset[str]]

    def usable(self) -> bool:
        return self.present and self.complete

    def importers(self, units: set[str]) -> dict[str, int]:
        """Each unit that imports one of `units`, with its shortest hop count."""
        depth: dict[str, int] = {}
        frontier = set(units)
        hops = 0
        while frontier:
            hops += 1
            frontier = {
                importer
                for importer, imported in self.imports.items()
                if imported & frontier and importer not in depth and importer not in units
            }
            for importer in frontier:
                depth[importer] = hops
        return depth


@dataclass(frozen=True)
class SelectorEvidence:
    present: bool
    status: str
    reason: str
    full_run: tuple[str, ...]
    sees_cascades: bool
    subset: dict[str, tuple[str, ...]]
    units: frozenset[str]

    def trusted(self) -> bool:
        # A producer writes not_run when no changed file can be in the selector's answer, so that answer is empty. A
        # missing file also reads as not_run, but nothing then says the answer is empty, so it stays untrusted.
        return self.status == "ok" or (self.present and self.status == "not_run")

    def files(self, variants: tuple[str, ...]) -> list[str]:
        return sorted({file for variant in variants for file in self.subset.get(variant, ())})


@dataclass(frozen=True)
class ReachEvidence:
    present: bool
    complete: bool
    reason: str
    targets: frozenset[str]


@dataclass(frozen=True)
class LinkedChange:
    """A changed path read at a link's location: `path` is where the link makes the change land."""

    path: str
    changed: str
    link: str


@dataclass(frozen=True)
class LinksEvidence:
    """Tracked symbolic links, each with every repo path it runs through: the hops of its chain and their real
    locations. One pair per link and path."""

    present: bool
    reason: str
    pairs: tuple[tuple[str, str], ...]

    def linked_changes(self, files: tuple[str, ...]) -> list[LinkedChange]:
        found: list[LinkedChange] = []
        for link, target in self.pairs:
            for file in files:
                if file == target:
                    found.append(LinkedChange(link, file, link))
                elif file.startswith(f"{target}/"):
                    found.append(LinkedChange(link + file[len(target) :], file, link))
                elif target.startswith(f"{file}/"):
                    # The changed path is a directory link on the way to the target, so the chain itself changed.
                    found.append(LinkedChange(link, file, link))
        return sorted(set(found), key=lambda change: (change.path, change.changed))


@dataclass(frozen=True)
class EvidenceSet:
    graph: GraphEvidence
    selectors: dict[str, SelectorEvidence]
    reach: dict[str, ReachEvidence] = field(default_factory=dict)
    # None when the config names no links evidence, so the repo has no links to follow.
    links: LinksEvidence | None = None
    # The sha256 of the bytes of each evidence file that was read, by file name.
    digests: dict[str, str] = field(default_factory=dict)


class MalformedEvidence(Exception):
    pass


class EvidenceFields:
    """Typed reads from one evidence object. A wrong type raises MalformedEvidence, so the file reads as unknown.

    Without the check a string where a list belongs would be read one character at a time and could narrow the plan.
    """

    def __init__(self, data: Any, where: str) -> None:
        if not isinstance(data, dict):
            raise MalformedEvidence(f"{where} is not an object")
        self.data = data
        self.where = where

    def _is_strings(self, value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    def require(self, key: str) -> None:
        if key not in self.data:
            raise MalformedEvidence(f"{self.where} has no {key}")

    def strings(self, key: str) -> list[str]:
        value = self.data.get(key, [])
        if not self._is_strings(value):
            raise MalformedEvidence(f"{self.where} {key} is not a list of strings")
        return value

    def flag(self, key: str) -> bool:
        value = self.data.get(key)
        if not isinstance(value, bool):
            raise MalformedEvidence(f"{self.where} {key} is not true or false")
        return value

    def table(self, key: str) -> dict[str, Any]:
        value = self.data.get(key, {})
        if not isinstance(value, dict):
            raise MalformedEvidence(f"{self.where} {key} is not an object")
        return value

    def string_lists(self, key: str) -> dict[str, list[str]]:
        lists: dict[str, list[str]] = {}
        for name, value in self.table(key).items():
            if not self._is_strings(value):
                raise MalformedEvidence(f"{self.where} {key}.{name} is not a list of strings")
            lists[name] = value
        return lists


class EvidenceReader:
    """Reads evidence files. A missing or malformed file reads as unknown, which widens the plan.

    A reach file is read only when one of its triggers is among the changed files, since nothing else uses it. Any
    changed file counts, because a joining file that is not admitted fires its triggers too.
    """

    FORMAT = 1

    def __init__(
        self,
        directory: Path | None,
        root: Path,
        revisions: Revisions,
        require_stamps: bool,
    ) -> None:
        self.directory = directory
        self.root = root
        self.revisions = revisions
        self.require_stamps = require_stamps
        self.digests: dict[str, str] = {}

    def read(self, config: Config, changes: ChangeSet) -> EvidenceSet:
        self.digests = {}
        graph = self._graph(config)
        selectors = {
            source.name: self._selector(source.file, self._variants_reading(config, source.name))
            for source in config.evidence_of_kind("selector")
        }
        reach: dict[str, ReachEvidence] = {}
        for source in config.evidence_of_kind("reach"):
            if any(source.triggers.match(file) for file in changes.files):
                reach[source.name] = self._reach(source.file)
            else:
                reach[source.name] = ReachEvidence(False, False, "not read: no trigger changed", frozenset())
        link_sources = config.evidence_of_kind("links")
        links = self._links(link_sources[0].file) if link_sources else None
        return EvidenceSet(graph=graph, selectors=selectors, reach=reach, links=links, digests=dict(self.digests))

    def _path(self, file: str) -> tuple[Path | None, str]:
        """Where `file` sits, or None with the reason it may not be read.

        Evidence inside --root could come from the change it plans, so a change could narrow its own plan.
        """
        if self.directory is None:
            return None, "no --evidence-dir given"
        root = self.root.resolve()
        directory = self.directory.resolve()
        if directory.is_relative_to(root):
            return None, f"the evidence directory {directory} is inside --root {root}"
        path = (directory / file).resolve()
        if path.is_relative_to(root):
            return None, f"{file} resolves to {path}, inside --root {root}"
        return path, ""

    def _stamp_problem(self, file: str, data: dict[str, Any], reads_base: bool) -> str:
        """Why the file's base or head stamp rules it out, or "" when the stamps fit this run.

        Every producer reads the head tree, so a required stamp is always the head. A producer that also reads the
        base, such as a selector or a reach, answers for one diff only, so it needs a base stamp too. The graph and the
        links describe the head tree alone, and Hoglint writes no base stamp.
        """
        for key, expected in (("base", self.revisions.base), ("head", self.revisions.head)):
            stamp = data.get(key)
            if stamp is None:
                if self.require_stamps and (key == "head" or reads_base):
                    return f"{file} has no {key} stamp"
                continue
            if expected is not None and stamp != expected:
                return f"{file} describes {key} {stamp}, not {expected}"
        return ""

    def _load(self, file: str, reads_base: bool = False) -> tuple[dict[str, Any] | None, str]:
        path, reason = self._path(file)
        if path is None:
            return None, reason
        if not path.exists():
            return None, f"{file} is missing"
        try:
            raw = path.read_bytes()
        except OSError as error:
            return None, f"{file} is unreadable: {error}"
        self.digests[file] = hashlib.sha256(raw).hexdigest()
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as error:
            return None, f"{file} is unreadable: {error}"
        if not isinstance(data, dict) or data.get("format") != self.FORMAT:
            return None, f"{file} is not format {self.FORMAT}"
        reason = self._stamp_problem(file, data, reads_base)
        if reason:
            return None, reason
        return data, ""

    def _graph(self, config: Config) -> GraphEvidence:
        sources = config.evidence_of_kind("graph")
        unknown = GraphEvidence(False, False, "no graph evidence is configured", GlobSet([]), frozenset(), {}, {})
        if not sources:
            return unknown
        data, reason = self._load(sources[0].file)
        if data is None:
            return GraphEvidence(False, False, reason, GlobSet([]), frozenset(), {}, {})
        file = sources[0].file
        complete = data.get("complete") is True
        try:
            fields = EvidenceFields(data, file)
            # A non-isolated unit's test change cascades as `test_cascade`, which a stage can defer, where a watched or
            # deleted test of an isolated unit is a contract change. So a missing units table or isolated flag would
            # read an isolated unit as non-isolated and narrow the plan. A unit the table leaves out still counts as
            # non-isolated, so a producer must list every unit that can be isolated.
            fields.require("units")
            units = {
                unit: EvidenceFields(entry, f"{file} unit {unit}") for unit, entry in fields.table("units").items()
            }
            isolated = frozenset(unit for unit, entry in units.items() if entry.flag("isolated"))
            # An empty watched list hides an isolated unit's contract changes, an empty imports table hides every
            # importer, and empty covers hide deleted unit files, so each narrows the plan. A missing one is unknown,
            # not empty. A unit that imports nothing may still be left out of the imports table.
            for unit in isolated:
                units[unit].require("watched")
            fields.require("imports")
            fields.require("covers")
            return GraphEvidence(
                present=True,
                complete=complete,
                reason="" if complete else f"{file} says it is incomplete",
                covers=GlobSet(fields.strings("covers")),
                isolated=isolated,
                watched={unit: frozenset(entry.strings("watched")) for unit, entry in units.items()},
                imports={unit: frozenset(imported) for unit, imported in fields.string_lists("imports").items()},
            )
        except MalformedEvidence as error:
            return GraphEvidence(False, False, f"malformed: {error}", GlobSet([]), frozenset(), {}, {})

    def _variants_reading(self, config: Config, selector: str) -> frozenset[str]:
        return frozenset(
            variant for suite in config.suites if suite.subset_from == selector for variant in suite.variants
        )

    def _selector(self, file: str, variants: frozenset[str]) -> SelectorEvidence:
        data, reason = self._load(file, reads_base=True)
        if data is None:
            return SelectorEvidence(False, "not_run", reason, (), False, {}, frozenset())
        status = data.get("status")
        if status not in ("ok", "failed", "not_run", "disabled"):
            return SelectorEvidence(True, "failed", f"{file} has status {status!r}", (), False, {}, frozenset())
        if status == "not_run":
            # not_run stands for an ok answer that sees cascades and names nothing, so a cascade stays waivable after a
            # full pass. A file that says otherwise contradicts its status, and dropping those fields would trust an
            # answer the producer did not give. A field of the wrong type, such as `units: null`, is no answer either.
            try:
                fields = EvidenceFields(data, file)
                fields.strings("full_run")
                fields.string_lists("subset")
                fields.strings("units")
            except MalformedEvidence as error:
                return SelectorEvidence(True, "failed", f"malformed: {error}", (), False, {}, frozenset())
            contradicting = [key for key in ("full_run", "subset", "units") if data.get(key)]
            if data.get("sees_cascades", True) is not True:
                contradicting.append("sees_cascades")
            if contradicting:
                reason = f"malformed: {file} is not_run but sets {', '.join(contradicting)}"
                return SelectorEvidence(True, "failed", reason, (), False, {}, frozenset())
            return SelectorEvidence(True, "not_run", str(data.get("reason", "")), (), True, {}, frozenset())
        if status == "disabled":
            return SelectorEvidence(True, "disabled", str(data.get("reason", "")), (), False, {}, frozenset())
        try:
            fields = EvidenceFields(data, file)
            if status == "ok":
                # A trusted answer without a subset selects no test, without full_run requests no full run, and without
                # units names no unit, so each would narrow the plan. A missing one is unknown, not empty.
                fields.require("subset")
                fields.require("full_run")
                fields.require("units")
            subset = {variant: tuple(sorted(files)) for variant, files in fields.string_lists("subset").items()}
            # A name that is no repo path, such as "", still counts as a selected test, so a suite would run a subset
            # with no runnable file where an empty selection widens.
            unusable = sorted({repr(name) for files in subset.values() for name in files if not is_repo_path(name)})
            if unusable:
                raise MalformedEvidence(f"{file} subset names {', '.join(unusable)}, which is no test path")
            # No suite runs the tests listed under a variant it does not configure. Trusting such an answer would let
            # its files stand in for a cascade while every configured variant defers, so the suite would run nothing.
            unknown = sorted(set(subset) - variants)
            if unknown:
                raise MalformedEvidence(f"{file} subset names {', '.join(unknown)}, which no suite reading it runs")
            return SelectorEvidence(
                present=True,
                status=status,
                reason=str(data.get("reason", "")),
                full_run=tuple(sorted(fields.strings("full_run"))),
                sees_cascades=data.get("sees_cascades") is True,
                subset=subset,
                units=frozenset(fields.strings("units")),
            )
        except MalformedEvidence as error:
            return SelectorEvidence(True, "failed", f"malformed: {error}", (), False, {}, frozenset())

    def _reach(self, file: str) -> ReachEvidence:
        data, reason = self._load(file, reads_base=True)
        if data is None:
            return ReachEvidence(False, False, reason, frozenset())
        try:
            targets = EvidenceFields(data, file).strings("targets")
        except MalformedEvidence as error:
            return ReachEvidence(True, False, f"malformed: {error}", frozenset())
        complete = data.get("complete") is True
        # A complete file with no targets field would read as "reaches nothing", so only an explicit list counts.
        if complete and "targets" not in data:
            return ReachEvidence(True, False, f"malformed: {file} says it is complete but has no targets", frozenset())
        return ReachEvidence(
            present=True,
            complete=complete,
            reason="" if complete else f"{file} says it is incomplete",
            targets=frozenset(targets),
        )

    def _links(self, file: str) -> LinksEvidence:
        data, reason = self._load(file)
        if data is None:
            return LinksEvidence(False, reason, ())
        # A file without a links field would read as "no links", which drops every linked change.
        if "links" not in data:
            return LinksEvidence(False, f"malformed: {file} has no links", ())
        entries = data["links"]
        if not isinstance(entries, list):
            return LinksEvidence(False, f"malformed: {file} links is not a list", ())
        pairs: list[tuple[str, str]] = []
        for entry in entries:
            if not (
                isinstance(entry, dict) and isinstance(entry.get("link"), str) and isinstance(entry.get("target"), str)
            ):
                return LinksEvidence(False, f"malformed: {file} has a link entry without a link and a target", ())
            # Links match changed paths by string comparison, so `apps//x`, `./apps/x` or `apps/x/` would match no
            # changed path and drop every change the link carries.
            for path in (entry["link"], entry["target"]):
                if not is_repo_path(path):
                    return LinksEvidence(
                        False, f"malformed: {file} has the link path {path!r}, which is not normalized", ()
                    )
            pairs.append((entry["link"], entry["target"]))
        return LinksEvidence(True, "", tuple(pairs))
