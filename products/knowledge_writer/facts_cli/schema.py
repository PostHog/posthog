"""Pure-stdlib enums, domain records, and command payload schemas for the `facts` CLI."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .rules import (
    CONTESTABLE_RULES as CONTESTABLE_RULES,
    RULES as RULES,
    Rule as Rule,
    RuleLevel as RuleLevel,
)

EXIT_OK = 0
EXIT_VALIDATION_ERROR = 1
EXIT_USAGE_ERROR = 2

FACTS_PRODUCT_ENV = "FACTS_PRODUCT"
FACTS_STAGE_ENV = "FACTS_STAGE"
FACTS_RUN_ID_ENV = "FACTS_RUN_ID"
FACTS_REPO_DIR_ENV = "FACTS_REPO_DIR"
DOCS_REPO_DIR_ENV = "DOCS_REPO_DIR"
SOURCE_REPO_DIR_ENV = "SOURCE_REPO_DIR"
FACTS_TRIAGED_STATE_ENV = "FACTS_TRIAGED_STATE"
# Path to the unified diff of the source change that `propose`, `settle` and `export` check against.
FACTS_DIFF_ENV = "FACTS_DIFF"
# Commit sha of the docs repository that the run's docs change is measured against. Never the docs repo's HEAD.
FACTS_DOCS_BASE_ENV = "FACTS_DOCS_BASE"

DEFAULT_STAGED_CHANGE_RELPATH = ".git/facts-change.json"
STAGED_CHANGE_FORMAT_VERSION = 1
SUPPORTED_STAGED_CHANGE_VERSIONS: frozenset[int] = frozenset({STAGED_CHANGE_FORMAT_VERSION})

CODE_RE = re.compile(r"^([A-Z0-9]+(?:-[A-Z0-9]+)*)-([A-Z0-9]+)-(P|F|PR|D|C)-(\d+)$")
STRUCT_CODE_RE = re.compile(r"^([A-Z0-9]+(?:-[A-Z0-9]+)*)-(\d+)(?:\.(\d+))?$")
CLAIM_CODE_RE = re.compile(r"^([A-Z0-9]+(?:-[A-Z0-9]+)*)-ALL-C-(\d+)$")
CLAIM_ID_RE = re.compile(r"^CLM-(?:[A-Za-z0-9-]+-)?(\d+)$")


class _StrValueEnum(str, Enum):
    def __str__(self) -> str:
        return self.value


class FactState(_StrValueEnum):
    PROPOSED = "proposed"
    FRESH = "fresh"
    RECHECK = "recheck"
    STALE = "stale"
    GONE = "gone"
    UPDATING = "updating"
    RETIRED = "retired"


class ClaimState(_StrValueEnum):
    STRUCTURAL = "structural"
    UNVERIFIED = "unverified"
    UNBOUND = "unbound"
    PROSE_BACKED = "prose-backed"
    FRESH = "fresh"
    STALE = "stale"
    CONTRADICTED = "contradicted"
    UNVERIFIED_HUMAN = "unverified_human"


class CallerRole(_StrValueEnum):
    JUDGE = "judge"
    WRITER = "writer"
    SERVER = "server"


class CheckAction(_StrValueEnum):
    NOOP = "noop"
    TIP_BUMP_ONLY = "tip_bump_only"
    TRIAGE = "triage"


class SettleOutcome(_StrValueEnum):
    MERGED = "merged"
    CLOSED = "closed"


class PinDeltaKind(_StrValueEnum):
    SAME = "same"
    RECHECK = "recheck"
    STALE = "stale"
    GONE = "gone"
    RELOCATED = "relocated"


class VerdictKind(_StrValueEnum):
    CLEAR = "clear"
    CONTRADICTED = "contradicted"


ROLE_ALLOWED_COMMANDS: Mapping[CallerRole, frozenset[str]] = {
    CallerRole.JUDGE: frozenset({"check", "query", "impact", "judge", "groom"}),
    CallerRole.WRITER: frozenset({"query", "impact", "propose", "edit", "retire", "bind", "export", "contest"}),
    CallerRole.SERVER: frozenset({"settle", "verify"}),
}

# The only commands that run with no role set. Every command that writes needs a role.
ROLE_FREE_COMMANDS: frozenset[str] = frozenset({"query", "impact"})

ALL_COMMANDS: tuple[str, ...] = (
    "check",
    "query",
    "impact",
    "judge",
    "groom",
    "propose",
    "edit",
    "retire",
    "bind",
    "export",
    "settle",
    "verify",
    "contest",
)


class FactsError(Exception):
    """Base error mapped to a deterministic CLI exit code."""

    exit_code: int = EXIT_VALIDATION_ERROR


class FactsValidationError(FactsError):
    """Invariant, quote, symbol, state-transition, or role violation (exit 1)."""

    exit_code: int = EXIT_VALIDATION_ERROR


class FactsUsageError(FactsError):
    """Invalid CLI flags, malformed stdin JSON, or missing required options (exit 2)."""

    exit_code: int = EXIT_USAGE_ERROR


@dataclass(frozen=True, kw_only=True, slots=True)
class PinSpec:
    repo: str
    path: str
    symbol: str
    quote: str


@dataclass(frozen=True, kw_only=True, slots=True)
class Pin:
    repo: str
    path: str
    symbol: str
    commit: str
    md5: str
    quote: str
    start_line: int | None = None
    end_line: int | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class FactPort:
    """A port a fact touches. `direction` is one of `emit`, `write`, `handle`, `read`, `guard`."""

    kind: str
    direction: str
    key: str


@dataclass(frozen=True, kw_only=True, slots=True)
class Fact:
    code: str
    state: FactState
    surface: str
    summary: str
    pins: tuple[Pin, ...]
    flag: str | None = None
    kind: str = "fact"
    run_id: str | None = None
    prev_state: FactState | None = None
    prev_summary: str | None = None
    prev_pins: tuple[Pin, ...] = ()
    replaced_by: str | None = None
    retire_reason: str | None = None
    internal_execution: bool = False
    leaf_key: str = ""
    section_key: str = ""
    raw_rows: tuple[dict[str, object], ...] = ()
    ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class RetiredTombstone:
    code: str
    surface: str
    kind: str
    summary: str
    reason: str
    retired_at: str
    replaced_by: str | None = None
    run_id: str | None = None
    leaf_key: str = ""
    op: str = "retire"


@dataclass(frozen=True, kw_only=True, slots=True)
class Claim:
    claim_id: str
    page: str
    line: int
    state: ClaimState
    text: str
    end_line: int | None = None
    codes: tuple[str, ...] = ()
    cross_codes: tuple[str, ...] = ()
    prose_ref: str | None = None
    pending_run_id: str | None = None
    prev_state: ClaimState | None = None
    heading_path: str = ""
    reason: str | None = None
    page_url: str = ""
    piece_id: str = ""
    # Why the piece was written and which facts support it. `rule` is reserved for text no fact backs.
    why: str | None = None
    rule: str | None = None
    exception: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class SeamFact:
    product: str
    code: str
    summary: str
    surface: str = "api"
    repo: str = ""
    path: str = ""
    symbol: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class ProductScopeConfig:
    product: str
    prefix: str
    claim_prefix: str = ""
    docs_roots: tuple[str, ...] = ("contents/docs",)
    repo_prefixes: Mapping[str, tuple[str, ...]] | None = None
    required_seams: tuple[str, ...] = ()
    excluded_patterns: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedException:
    """A writer's explicit, reasoned exception to one policy rule for one target."""

    rule: str
    target: str
    why: str


@dataclass(frozen=True, kw_only=True, slots=True)
class RecordedException:
    """An exception recorded in the codes file when a pull request merges."""

    run_id: str
    pr: int
    rule: str
    target: str
    why: str
    date: str


@dataclass(frozen=True, kw_only=True, slots=True)
class SettledRunRecord:
    run_id: str
    pr: int
    outcome: SettleOutcome
    settled_at: str = ""


@dataclass(frozen=False, kw_only=True, slots=True)
class FactsRegister:
    product: str
    prefix: str
    claim_prefix: str = ""
    code_width: int = 6
    repos: dict[str, str] = field(default_factory=dict)
    repo_slugs: dict[str, str] = field(default_factory=dict)
    code_referenced_hash: str | None = None
    structural_codes: list[str] = field(default_factory=list)
    facts: dict[str, Fact] = field(default_factory=dict)
    fact_rows: tuple[dict[str, object], ...] = ()
    retired: dict[str, RetiredTombstone] = field(default_factory=dict)
    claims: dict[str, Claim] = field(default_factory=dict)
    claim_aliases: dict[str, str] = field(default_factory=dict)
    seams: dict[str, tuple[SeamFact, ...]] = field(default_factory=dict)
    staged_runs: dict[str, object] = field(default_factory=dict)
    settled_runs: dict[str, SettledRunRecord] = field(default_factory=dict)
    scope: ProductScopeConfig | None = None
    codes_meta: dict[str, object] = field(default_factory=dict)
    docsmap_meta: dict[str, object] = field(default_factory=dict)
    outline_refs: dict[str, str] = field(default_factory=dict)
    codes_loaded: bool = True
    claims_loaded: bool = True


@dataclass(frozen=True, kw_only=True, slots=True)
class FactsWorkspace:
    facts_dir: Path
    docs_dir: Path
    source_dirs: Mapping[str, Path]
    role: CallerRole | None = None
    run_id: str | None = None
    triaged_state_json: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class CheckInput:
    product: str
    repo: str | None = None
    commit: str | None = None
    diff_path: Path | None = None
    title: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class CheckFactRef:
    code: str
    repo: str
    path: str
    symbol: str


@dataclass(frozen=True, kw_only=True, slots=True)
class CheckFactsDelta:
    recheck: tuple[CheckFactRef, ...] = ()
    stale: tuple[CheckFactRef, ...] = ()
    gone: tuple[CheckFactRef, ...] = ()
    relocated: tuple[CheckFactRef, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class CheckReachedClaim:
    """A claim made stale because it cites a fact reached from an invalidated fact, with the path that reached it.

    `direction` is `downstream` (through ports the changed fact produces), `upstream` (through ports it consumes,
    or through code that references its symbol by name, as `ref:<symbol>` hops), or `procedure` (through outline
    procedures and use cases, as `proc:<code>` and `uc:<code>` hops).
    """

    claim_id: str
    via: tuple[str, ...]
    product: str = ""
    direction: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class CheckClaimsDelta:
    stale: tuple[str, ...] = ()
    unverified_human: tuple[str, ...] = ()
    reached: tuple[CheckReachedClaim, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class CheckSymbolRef:
    repo: str
    path: str
    symbol: str


@dataclass(frozen=True, kw_only=True, slots=True)
class ProcedureImpactHit:
    code: str
    id: str
    section_key: str
    goal: str
    via: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class UseCaseImpactHit:
    code: str
    key: str
    goal: str
    live_doc_pages: tuple[str, ...] = ()
    via: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class CheckOutput:
    action: CheckAction
    tip_bumped: int
    facts: CheckFactsDelta
    claims: CheckClaimsDelta
    unmapped_files: tuple[str, ...] = ()
    # Symbols that contain a line the diff adds and that no live fact pins.
    unmapped_symbols: tuple[CheckSymbolRef, ...] = ()
    procedures: tuple[ProcedureImpactHit, ...] = ()
    use_cases: tuple[UseCaseImpactHit, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class QueryInput:
    product: str
    text: str
    surfaces: tuple[str, ...] = ()
    states: tuple[FactState, ...] = ()
    limit: int = 20


@dataclass(frozen=True, kw_only=True, slots=True)
class QueryMatch:
    code: str
    state: FactState
    surface: str
    summary: str
    flag: str | None
    pins: tuple[Pin, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class QueryOutput:
    matches: tuple[QueryMatch, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class ImpactInput:
    product: str
    codes: tuple[str, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class ImpactClaimHit:
    claim_id: str
    line: int
    state: ClaimState
    text: str
    codes: tuple[str, ...]
    cross_codes: tuple[str, ...] = ()
    # How the claim was reached: fact codes with `<kind>:<key>` ports, `ref:<symbol>` hops, or `proc:`/`uc:` hops.
    via: tuple[str, ...] = ()
    # `downstream`, `upstream`, or `procedure` for a reached claim, empty for a direct claim of a changed fact.
    direction: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class ImpactPage:
    page: str
    claims: tuple[ImpactClaimHit, ...]
    product: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class ImpactSeamHit:
    product: str
    code: str
    summary: str


@dataclass(frozen=True, kw_only=True, slots=True)
class ImpactOutput:
    pages: tuple[ImpactPage, ...]
    seams: tuple[ImpactSeamHit, ...] = ()
    procedures: tuple[ProcedureImpactHit, ...] = ()
    use_cases: tuple[UseCaseImpactHit, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class JudgeInput:
    product: str
    claim_id: str
    verdict: VerdictKind
    reason: str


@dataclass(frozen=True, kw_only=True, slots=True)
class JudgeOutput:
    claim_id: str
    page: str
    prev_state: ClaimState
    state: ClaimState
    refreshed_facts: tuple[str, ...]
    reason: str


@dataclass(frozen=True, kw_only=True, slots=True)
class GroomVerdictInput:
    claim_id: str
    verdict: VerdictKind
    reason: str


@dataclass(frozen=True, kw_only=True, slots=True)
class GroomInput:
    product: str
    verdicts: tuple[GroomVerdictInput, ...]
    batch: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class GroomOutput:
    claim_id: str
    page: str
    prev_state: ClaimState
    state: ClaimState
    reason: str


@dataclass(frozen=True, kw_only=True, slots=True)
class GroomBatchOutput:
    verdicts: tuple[GroomOutput, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class ProposeDraftInput:
    surface: str
    summary: str
    pins: tuple[PinSpec, ...]
    flag: str | None = None
    ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class ProposeInput:
    product: str
    run_id: str
    facts: tuple[ProposeDraftInput, ...]
    batch: bool = False
    diff_path: Path | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class ProposeOutput:
    code: str
    state: FactState
    run_id: str
    pins: tuple[Pin, ...]
    ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class ProposeBatchOutput:
    facts: tuple[ProposeOutput, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class EditDraftInput:
    code: str
    summary: str | None = None
    pins: tuple[PinSpec, ...] = ()
    ports: tuple[FactPort, ...] | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class EditInput:
    product: str
    run_id: str
    edits: tuple[EditDraftInput, ...]
    batch: bool = False
    diff_path: Path | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class EditOutput:
    code: str
    prev_state: FactState
    state: FactState
    run_id: str
    pins: tuple[Pin, ...]
    affected_claims: tuple[str, ...]
    ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class EditBatchOutput:
    edits: tuple[EditOutput, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class RetireInput:
    product: str
    code: str
    reason: str
    replaced_by: str | None = None
    run_id: str | None = None
    force: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class RetireOutput:
    code: str
    prev_state: FactState
    state: FactState
    replaced_by: str | None
    unbound_claims: tuple[str, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class BindDraftInput:
    line: int | None = None
    claim_id: str | None = None
    codes: tuple[str, ...] = ()
    prose: str | None = None
    why: str | None = None
    structural: bool = False
    rule: str | None = None
    removed: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class BindInput:
    product: str
    page: str
    bindings: tuple[BindDraftInput, ...]
    run_id: str | None = None
    batch: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class BindOutput:
    claim_id: str
    page: str
    line: int
    state: ClaimState
    pending_run_id: str | None
    codes: tuple[str, ...]
    prose: str | None = None
    end_line: int | None = None
    why: str | None = None
    rule: str | None = None
    removed: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class BindBatchOutput:
    bindings: tuple[BindOutput, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class ExportInput:
    product: str
    run_id: str
    out_path: Path
    docs_base: str | None = None
    diff_path: Path | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class ExportOutput:
    run_id: str
    out: str
    proposed: tuple[str, ...]
    updating: tuple[str, ...]
    retired: tuple[str, ...]
    bindings: tuple[str, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class SettleInput:
    product: str
    run_id: str
    pr_number: int
    outcome: SettleOutcome
    staged_path: Path
    diff_path: Path | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class SettleFactTransition:
    code: str
    from_state: FactState
    to_state: FactState


@dataclass(frozen=True, kw_only=True, slots=True)
class SettleClaimTransition:
    claim_id: str
    from_state: ClaimState
    to_state: ClaimState


@dataclass(frozen=True, kw_only=True, slots=True)
class SettleCodeRemap:
    """A placeholder code from the form and the code the server assigned at settle."""

    placeholder: str
    code: str


@dataclass(frozen=True, kw_only=True, slots=True)
class SettleClaimRemap:
    """A placeholder claim id from the form and the claim id the server assigned at settle."""

    placeholder: str
    claim_id: str


@dataclass(frozen=True, kw_only=True, slots=True)
class SettleSkip:
    """An operation `settle --merged` did not apply, the `<level>:<id>` token of the rule it broke, and its target."""

    rule: str
    target: str


@dataclass(frozen=True, kw_only=True, slots=True)
class SettleOutput:
    run_id: str
    pr: int
    outcome: SettleOutcome
    facts: tuple[SettleFactTransition, ...]
    claims: tuple[SettleClaimTransition, ...]
    code_referenced_hash: str | None
    remapped: tuple[SettleCodeRemap, ...] = ()
    removed_claims: tuple[str, ...] = ()
    remapped_claims: tuple[SettleClaimRemap, ...] = ()
    exceptions: tuple[StagedException, ...] = ()
    # A merged pull request is always settled: an operation that breaks a rule is skipped and listed here.
    skipped: tuple[SettleSkip, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class VerifyInput:
    """The server's check of a staged form before any pull request exists. It writes nothing."""

    product: str
    run_id: str
    staged_path: Path
    diff_path: Path | None = None
    docs_base: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class VerifyOutput:
    run_id: str
    ok: bool
    exceptions: tuple[StagedException, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class ContestInput:
    product: str
    run_id: str
    rule: str
    target: str
    why: str = ""
    withdraw: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class ContestOutput:
    run_id: str
    rule: str
    target: str
    why: str = ""
    withdrawn: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str
