"""Judge-owned `judge` and `groom` verdict handlers (extracted from `check_cmd`)."""

from __future__ import annotations

from dataclasses import dataclass, replace

from .cmd_paths import load_check_register, product_repo_commit, read_safe_source, source_dir_for_repo
from .codes import normalize_repo_key, register_lock, save_register
from .docsmap import resolve_claim_id
from .rules import format_refusal
from .schema import (
    Claim,
    ClaimState,
    FactsRegister,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    GroomBatchOutput,
    GroomInput,
    GroomOutput,
    JudgeInput,
    JudgeOutput,
    Pin,
    VerdictKind,
)
from .slicing import slice_symbol

_JUDGE_CLEAR_STATES: frozenset[ClaimState] = frozenset({ClaimState.STALE})
_JUDGE_CONTRADICTED_STATES: frozenset[ClaimState] = frozenset({ClaimState.STALE, ClaimState.FRESH})
_GROOM_STATES: frozenset[ClaimState] = frozenset({ClaimState.UNVERIFIED_HUMAN})


@dataclass(frozen=True, kw_only=True, slots=True)
class _ClaimVerdictResult:
    claim: Claim
    prev_state: ClaimState
    next_state: ClaimState
    claim_id: str


def _try_promote_recheck_fact(workspace: FactsWorkspace, register: FactsRegister, code: str) -> bool:
    fact = register.facts.get(code)
    if fact is None or fact.state != FactState.RECHECK:
        return False
    if any(
        code in cl.codes and cl.state in (ClaimState.STALE, ClaimState.CONTRADICTED) for cl in register.claims.values()
    ):
        return False
    refreshed: list[Pin] = []
    for pin in fact.pins:
        text = read_safe_source(source_dir_for_repo(workspace, pin.repo), pin.path)
        sliced = slice_symbol(pin.repo, pin.path, text, pin.symbol) if text is not None else None
        if sliced is None or pin.quote not in sliced.text:
            return False
        repo_key = normalize_repo_key(pin.repo, register.repos)
        commit = product_repo_commit(register, pin.repo) or pin.commit or register.repos.get(repo_key) or ""
        refreshed.append(
            replace(pin, commit=commit, md5=sliced.md5, start_line=sliced.start_line, end_line=sliced.end_line)
        )
    register.facts[code] = replace(fact, state=FactState.FRESH, pins=tuple(refreshed), prev_state=None)
    return True


def _apply_claim_verdict(
    register: FactsRegister,
    raw_claim_id: str,
    verdict: VerdictKind,
    reason: str,
    *,
    allowed_states: frozenset[ClaimState],
    command_name: str,
) -> _ClaimVerdictResult:
    if not reason.strip():
        raise FactsValidationError(format_refusal("reason-required", raw_claim_id))
    if (cid := resolve_claim_id(register, raw_claim_id)) is None:
        raise FactsValidationError(format_refusal("unknown-claim", raw_claim_id))
    claim = register.claims[cid]
    if claim.state not in allowed_states:
        raise FactsValidationError(
            f"{command_name} does not allow {verdict.value!r} on {cid} in state {claim.state.value!r}."
        )
    next_state = ClaimState.FRESH if verdict == VerdictKind.CLEAR else ClaimState.CONTRADICTED
    updated = replace(claim, state=next_state, prev_state=claim.state, reason=reason.strip())
    register.claims[cid] = updated
    return _ClaimVerdictResult(claim=updated, prev_state=claim.state, next_state=next_state, claim_id=cid)


def apply_judge_verdict_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, payload: JudgeInput
) -> JudgeOutput:
    allowed = _JUDGE_CLEAR_STATES if payload.verdict == VerdictKind.CLEAR else _JUDGE_CONTRADICTED_STATES
    res = _apply_claim_verdict(
        register, payload.claim_id, payload.verdict, payload.reason, allowed_states=allowed, command_name="judge"
    )
    refreshed = (
        tuple(code for code in res.claim.codes if _try_promote_recheck_fact(workspace, register, code))
        if payload.verdict == VerdictKind.CLEAR
        else ()
    )
    return JudgeOutput(
        claim_id=res.claim_id,
        page=res.claim.page,
        prev_state=res.prev_state,
        state=res.next_state,
        refreshed_facts=refreshed,
        reason=res.claim.reason or "",
    )


def cmd_judge(workspace: FactsWorkspace, payload: JudgeInput) -> JudgeOutput:
    with register_lock(workspace.facts_dir, payload.product):
        register = load_check_register(workspace, payload.product)
        output = apply_judge_verdict_in_memory(workspace, register, payload)
        save_register(workspace.facts_dir, register)
        return output


def apply_groom_verdicts_in_memory(register: FactsRegister, payload: GroomInput) -> tuple[GroomOutput, ...]:
    out: list[GroomOutput] = []
    for item in payload.verdicts:
        res = _apply_claim_verdict(
            register, item.claim_id, item.verdict, item.reason, allowed_states=_GROOM_STATES, command_name="groom"
        )
        out.append(
            GroomOutput(
                claim_id=res.claim_id,
                page=res.claim.page,
                prev_state=res.prev_state,
                state=res.next_state,
                reason=res.claim.reason or "",
            )
        )
    return tuple(out)


def cmd_groom(workspace: FactsWorkspace, payload: GroomInput) -> GroomOutput | GroomBatchOutput:
    with register_lock(workspace.facts_dir, payload.product):
        register = load_check_register(workspace, payload.product)
        results = apply_groom_verdicts_in_memory(register, payload)
        save_register(workspace.facts_dir, register)
        return GroomBatchOutput(verdicts=results) if payload.batch else results[0]
