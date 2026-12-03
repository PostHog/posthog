"""Atomic file helpers and staged `.git/facts-change.json` serialization."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .schema import (
    ClaimState,
    FactPort,
    FactState,
    Pin,
    StagedException as StagedException,
)


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFactProposal:
    code: str
    surface: str
    summary: str
    pins: tuple[Pin, ...]
    flag: str | None = None
    ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFactEdit:
    code: str
    prev_state: FactState
    prev_summary: str
    prev_pins: tuple[Pin, ...]
    summary: str
    pins: tuple[Pin, ...]
    affected_claims: tuple[str, ...] = ()
    ports: tuple[FactPort, ...] = ()
    prev_ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedClaimSnapshot:
    claim_id: str
    prev_state: ClaimState
    prev_codes: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFactRetirement:
    code: str
    prev_state: FactState
    reason: str
    replaced_by: str | None = None
    unbound_claims: tuple[str, ...] = ()
    prev_surface: str = ""
    prev_kind: str = "fact"
    prev_summary: str = ""
    prev_pins: tuple[Pin, ...] = ()
    prev_flag: str | None = None
    prev_leaf_key: str = ""
    prev_section_key: str = ""
    prev_internal_execution: bool = False
    prev_claims: tuple[StagedClaimSnapshot, ...] = ()
    prev_ports: tuple[FactPort, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedClaimBinding:
    claim_id: str
    page: str
    line: int
    prev_state: ClaimState
    prev_codes: tuple[str, ...]
    codes: tuple[str, ...] = ()
    prose_ref: str | None = None
    text: str = ""
    existed_before_run: bool = False
    end_line: int | None = None
    why: str | None = None
    structural: bool = False
    rule: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedClaimRemoval:
    """A claim whose text the run deleted from its page, with the reason."""

    claim_id: str
    why: str


@dataclass(frozen=True, kw_only=True, slots=True)
class VerifiedQuoteEntry:
    code: str
    repo: str
    path: str
    quote: str


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFilePatch:
    path: str
    status: str
    content_b64: str = ""
    patch: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class StagedFactsChange:
    version: int
    product: str
    run_id: str
    base_sha: str = ""
    source_repository: str | None = None
    source_commit_sha: str | None = None
    branch_outcome: str = "facts_and_docs"
    proposed: tuple[StagedFactProposal, ...] = ()
    updating: tuple[StagedFactEdit, ...] = ()
    retired: tuple[StagedFactRetirement, ...] = ()
    bindings: tuple[StagedClaimBinding, ...] = ()
    contradicted_claims: tuple[str, ...] = ()
    bumped_pins: int = 0
    verified_quotes: tuple[VerifiedQuoteEntry, ...] = ()
    files: tuple[StagedFilePatch, ...] = ()
    removed_claims: tuple[StagedClaimRemoval, ...] = ()
    exceptions: tuple[StagedException, ...] = ()


def atomic_write_text(path: Path, content: str) -> None:
    raise NotImplementedError


def staged_runs_dir(facts_root: Path, product: str) -> Path:
    raise NotImplementedError


def pin_from_dict(raw: dict[str, object]) -> Pin:
    raise NotImplementedError


def pin_to_dict(pin: Pin) -> dict[str, object]:
    raise NotImplementedError


def _pins_from_list(items: object) -> tuple[Pin, ...]:
    raise NotImplementedError


def _strs_from_list(items: object) -> tuple[str, ...]:
    raise NotImplementedError


def _opt_str(value: object) -> str | None:
    raise NotImplementedError


def dump_staged_change(change: StagedFactsChange, path: Path) -> None:
    raise NotImplementedError


def _parse_staged_proposals(items: object) -> tuple[StagedFactProposal, ...]:
    raise NotImplementedError


def _parse_staged_edits(items: object) -> tuple[StagedFactEdit, ...]:
    raise NotImplementedError


def _parse_claim_snapshots(items: object) -> tuple[StagedClaimSnapshot, ...]:
    raise NotImplementedError


def _parse_staged_retirements(items: object) -> tuple[StagedFactRetirement, ...]:
    raise NotImplementedError


def _parse_staged_bindings(items: object) -> tuple[StagedClaimBinding, ...]:
    raise NotImplementedError


def _parse_verified_quotes(items: object) -> tuple[VerifiedQuoteEntry, ...]:
    raise NotImplementedError


def _parse_staged_files(items: object) -> tuple[StagedFilePatch, ...]:
    raise NotImplementedError


def load_staged_change(path: Path) -> StagedFactsChange:
    raise NotImplementedError


def _extract_hunks_only(diff_stdout: str) -> str:
    raise NotImplementedError


def _no_index_hunk_patch(base_text: str, head_text: str) -> str:
    raise NotImplementedError


def _patch_for_status_line(repo_root: Path, xy: str, rel_path: str) -> StagedFilePatch:
    raise NotImplementedError


def collect_git_staged_files(repo_root: Path, product: str) -> tuple[str, tuple[StagedFilePatch, ...]]:
    raise NotImplementedError
