"""Server-owned `facts verify` and `facts settle` command handlers."""

from __future__ import annotations

from dataclasses import dataclass

from .schema import (
    Claim,
    ClaimState,
    Fact,
    FactsRegister,
    FactState,
    FactsWorkspace,
    Pin,
    RetiredTombstone,
    SettleClaimTransition,
    SettleFactTransition,
    SettleInput,
    SettleOutput,
    VerifyInput as VerifyInput,
    VerifyOutput as VerifyOutput,
)
from .staged import StagedClaimBinding, StagedFactEdit, StagedFactProposal, StagedFactRetirement, StagedFactsChange


def _validate_updating_and_proposed(register: FactsRegister, staged: StagedFactsChange, run_id: str) -> None:
    raise NotImplementedError


def _validate_retired_and_bindings(register: FactsRegister, staged: StagedFactsChange, payload: SettleInput) -> None:
    raise NotImplementedError


def _validate_settle_preconditions(register: FactsRegister, staged: StagedFactsChange, payload: SettleInput) -> None:
    raise NotImplementedError


@dataclass(frozen=True, kw_only=True, slots=True)
class _RetirementMetadata:
    surface: str
    kind: str
    summary: str
    leaf_key: str


def _resolve_retirement_metadata(
    ret: StagedFactRetirement, live_fact: Fact | None, existing_tomb: RetiredTombstone | None
) -> _RetirementMetadata:
    raise NotImplementedError


def _proposal_leaf_key(prop: StagedFactProposal, existing_prop: Fact | None) -> str:
    raise NotImplementedError


def _build_tombstone(
    ret: StagedFactRetirement,
    live: Fact | None,
    prev_tomb: RetiredTombstone | None,
    repl: str | None,
    run_id: str,
    today: str,
) -> RetiredTombstone:
    raise NotImplementedError


def _clear_fact_run_state(
    fact: Fact, *, state: FactState, summary: str | None = None, pins: tuple[Pin, ...] | None = None
) -> Fact:
    raise NotImplementedError


def _clear_claim_run_state(claim: Claim, *, state: ClaimState, codes: tuple[str, ...] | None = None) -> Claim:
    raise NotImplementedError


def _unbind_claims_for_retirement(
    register: FactsRegister,
    ret: StagedFactRetirement,
    *,
    rebound_claim_ids: set[str],
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    raise NotImplementedError


def _apply_merged_updates(
    register: FactsRegister,
    updating: tuple[StagedFactEdit, ...],
    fact_transitions: list[SettleFactTransition],
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    raise NotImplementedError


def _apply_merged_proposals(
    register: FactsRegister, proposed: tuple[StagedFactProposal, ...], fact_transitions: list[SettleFactTransition]
) -> None:
    raise NotImplementedError


def _apply_merged_bindings(
    register: FactsRegister,
    bindings: tuple[StagedClaimBinding, ...],
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    raise NotImplementedError


def _settle_contradicted_claims(
    register: FactsRegister,
    contradicted_ids: tuple[str, ...],
    target_state: ClaimState,
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    raise NotImplementedError


@dataclass(frozen=True, kw_only=True, slots=True)
class _MergedSettlement:
    fact_transitions: list[SettleFactTransition]
    claim_transitions: list[SettleClaimTransition]
    merged_sha: str | None


def _apply_settle_merged(register: FactsRegister, staged: StagedFactsChange, today: str) -> _MergedSettlement:
    raise NotImplementedError


def _restore_claims_after_reverted_retirement(
    register: FactsRegister,
    ret: StagedFactRetirement,
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    raise NotImplementedError


def _revert_live_retirement(
    register: FactsRegister,
    ret: StagedFactRetirement,
    *,
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    raise NotImplementedError


def _settle_closed_retirement(
    register: FactsRegister,
    ret: StagedFactRetirement,
    *,
    run_id: str,
    today: str,
    burned_codes: set[str],
    fact_transitions: list[SettleFactTransition],
    claim_transitions: list[SettleClaimTransition],
    settled_claims: set[str],
) -> None:
    raise NotImplementedError


def _apply_settle_closed(
    register: FactsRegister, staged: StagedFactsChange, pr_number: int, today: str
) -> tuple[list[SettleFactTransition], list[SettleClaimTransition]]:
    raise NotImplementedError


def cmd_verify(workspace: FactsWorkspace, payload: VerifyInput) -> VerifyOutput:
    raise NotImplementedError


def cmd_settle(workspace: FactsWorkspace, payload: SettleInput) -> SettleOutput:
    raise NotImplementedError
