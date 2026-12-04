"""Judge-owned `check`, `judge`, and `groom` command handlers (with single-load batch helpers)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path

from .schema import (
    CheckFactRef,
    CheckInput,
    CheckOutput,
    Claim,
    ClaimState,
    Fact,
    FactsRegister,
    FactState,
    FactsWorkspace,
    GroomBatchOutput,
    GroomInput,
    GroomOutput,
    JudgeInput,
    JudgeOutput,
    Pin,
    PinDeltaKind,
    VerdictKind,
)

DIFF_HEADER_RE = re.compile("^diff --git a/(.+?) b/(.+?)$")
_UTC = UTC
_SKIP_WALK_DIRS: frozenset[str] = frozenset(
    (
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "target",
        "dist",
        "build",
        ".next",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    )
)
_JUDGE_CLEAR_STATES: frozenset[ClaimState] = frozenset({ClaimState.STALE})
_JUDGE_CONTRADICTED_STATES: frozenset[ClaimState] = frozenset({ClaimState.STALE, ClaimState.FRESH})
_GROOM_STATES: frozenset[ClaimState] = frozenset({ClaimState.UNVERIFIED_HUMAN})
_DELTA_TO_FACT_STATE: dict[PinDeltaKind, FactState] = {
    PinDeltaKind.RECHECK: FactState.RECHECK,
    PinDeltaKind.STALE: FactState.STALE,
    PinDeltaKind.GONE: FactState.GONE,
    PinDeltaKind.RELOCATED: FactState.FRESH,
}


def today_utc_iso() -> str:
    raise NotImplementedError


def source_dir_for_repo(workspace: FactsWorkspace, repo: str) -> Path | None:
    raise NotImplementedError


def is_docs_repo(repo: str) -> bool:
    raise NotImplementedError


def primary_source_repo_key(register: FactsRegister) -> str | None:
    raise NotImplementedError


def _repo_prefixes_for(repo: str, register: FactsRegister) -> tuple[str, ...]:
    raise NotImplementedError


def _is_path_in_scope(repo: str, path: str, register: FactsRegister) -> bool:
    raise NotImplementedError


def _parse_diff_paths(diff_text: str) -> list[str]:
    raise NotImplementedError


def _collect_repo_files(source_dir: Path | None, repo: str, register: FactsRegister) -> dict[str, str]:
    raise NotImplementedError


def _check_docs_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, repo: str, commit: str
) -> tuple[CheckOutput, bool]:
    raise NotImplementedError


def _mark_claims_stale_for_fact(register: FactsRegister, fact_code: str, stale_ids: list[str]) -> None:
    raise NotImplementedError


@dataclass(frozen=True, kw_only=True, slots=True)
class _SinglePinEval:
    pin: Pin
    bumped_count: int
    delta: tuple[PinDeltaKind, CheckFactRef] | None


def _evaluate_single_pin(
    pin: Pin,
    fact_code: str,
    *,
    commit: str,
    source_dir: Path | None,
    get_repo_files: Callable[[], dict[str, str]],
    excluded_patterns: tuple[str, ...],
) -> _SinglePinEval:
    raise NotImplementedError


def _evaluate_fact_pins(
    register: FactsRegister,
    fact: Fact,
    *,
    short_repo: str,
    commit: str,
    touched_set: set[str],
    has_diff: bool,
    source_dir: Path | None,
    get_repo_files: Callable[[], dict[str, str]],
    excluded_patterns: tuple[str, ...],
) -> tuple[int, tuple[PinDeltaKind, CheckFactRef] | None]:
    raise NotImplementedError


def apply_check_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, payload: CheckInput
) -> tuple[CheckOutput, bool]:
    raise NotImplementedError


def _load_check_register(workspace: FactsWorkspace, product: str) -> FactsRegister:
    raise NotImplementedError


def cmd_check(workspace: FactsWorkspace, payload: CheckInput) -> CheckOutput:
    raise NotImplementedError


def _try_promote_recheck_fact(workspace: FactsWorkspace, register: FactsRegister, code: str) -> bool:
    raise NotImplementedError


@dataclass(frozen=True, kw_only=True, slots=True)
class _ClaimVerdictResult:
    claim: Claim
    prev_state: ClaimState
    next_state: ClaimState
    reason: str


def _apply_claim_verdict(
    register: FactsRegister,
    raw_claim_id: str,
    verdict: VerdictKind,
    reason: str,
    *,
    allowed_states: frozenset[ClaimState],
    command_name: str,
) -> _ClaimVerdictResult:
    raise NotImplementedError


def apply_judge_verdict_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, payload: JudgeInput
) -> JudgeOutput:
    raise NotImplementedError


def cmd_judge(workspace: FactsWorkspace, payload: JudgeInput) -> JudgeOutput:
    raise NotImplementedError


def apply_groom_verdicts_in_memory(register: FactsRegister, payload: GroomInput) -> tuple[GroomOutput, ...]:
    raise NotImplementedError


def cmd_groom(workspace: FactsWorkspace, payload: GroomInput) -> GroomOutput | GroomBatchOutput:
    raise NotImplementedError
