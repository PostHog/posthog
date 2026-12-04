"""Shared exception-waiver and `settle --merged` planning helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from .codes import mint_claim_id, mint_fact_code
from .docsmap import resolve_claim_id
from .mdx import is_page_under_docs_roots
from .rules import CONTESTABLE_RULES, format_refusal, refusal_token
from .schema import (
    Claim,
    ClaimState,
    Fact,
    FactsRegister,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    Pin,
    SettleClaimRemap,
    SettleCodeRemap,
    SettleSkip,
    StagedException,
)
from .staged import (
    StagedClaimBinding,
    StagedClaimRemoval,
    StagedFactEdit,
    StagedFactProposal,
    StagedFactRetirement,
    StagedFactsChange,
)
from .validate_docs import AnchoredBinding, DocIssue, check_post_binding_claims, validate_docs_operations
from .validate_facts import FactIssue, validate_fact_operations


class ExceptionKey(NamedTuple):
    rule: str
    target: str


class AppliedProposal(NamedTuple):
    proposal: StagedFactProposal
    code: str
    pins: tuple[Pin, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class RuleViolation:
    rule_id: str
    target: str
    detail: str = ""
    op_kind: str = "form"
    op_id: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class ResolvedMergedBinding:
    binding: StagedClaimBinding
    assigned_claim_id: str
    final_codes: tuple[str, ...]
    merged_line: int
    merged_end_line: int
    merged_text: str
    target_state: ClaimState
    exception_rule: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class SettlePlan:
    applied_proposals: tuple[AppliedProposal, ...]
    applied_edits: tuple[tuple[StagedFactEdit, tuple[Pin, ...]], ...]
    applied_retirements: tuple[tuple[StagedFactRetirement, str | None], ...]
    applied_bindings: tuple[ResolvedMergedBinding, ...]
    applied_removals: tuple[StagedClaimRemoval, ...]
    remapped_codes: tuple[SettleCodeRemap, ...]
    remapped_claims: tuple[SettleClaimRemap, ...]
    granted_exceptions: tuple[StagedException, ...]
    skipped: tuple[SettleSkip, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class _PartitionedExceptions:
    violations: list[RuleViolation]
    candidates: dict[ExceptionKey, StagedException]
    ordered: list[StagedException]


@dataclass(frozen=True, kw_only=True, slots=True)
class _ResolvedBindings:
    accepted: list[AnchoredBinding]
    violations: list[RuleViolation]
    claim_exceptions: dict[str, str]


@dataclass(frozen=True, kw_only=True, slots=True)
class _MintedProposals:
    applied: list[AppliedProposal]
    code_remap: dict[str, str]
    remaps: list[SettleCodeRemap]


def from_issues(items: Sequence[FactIssue | DocIssue]) -> list[RuleViolation]:
    return [
        RuleViolation(rule_id=i.rule_id, target=i.target, detail=i.detail, op_kind=i.op_kind, op_id=i.op_id)
        for i in items
    ]


def exc_violation(rule_id: str, exc: StagedException) -> RuleViolation:
    return RuleViolation(
        rule_id=rule_id,
        target=exc.target,
        detail=f"{exc.rule} on {exc.target}",
        op_kind="exception",
        op_id=f"{exc.rule}:{exc.target}",
    )


def partition_exceptions(exceptions: Sequence[StagedException]) -> _PartitionedExceptions:
    violations: list[RuleViolation] = []
    candidates: dict[ExceptionKey, StagedException] = {}
    ordered: list[StagedException] = []
    for exc in exceptions:
        key = ExceptionKey(rule=exc.rule, target=exc.target)
        if exc.rule not in CONTESTABLE_RULES:
            violations.append(exc_violation("cannot-waive", exc))
        elif not exc.why.strip():
            violations.append(exc_violation("reason-required", exc))
        elif key not in candidates:
            candidates[key] = exc
            ordered.append(exc)
    return _PartitionedExceptions(violations=violations, candidates=candidates, ordered=ordered)


def apply_waivers_to_doc_issues(
    issues: Sequence[DocIssue],
    candidates: Mapping[ExceptionKey, StagedException],
    used_keys: set[ExceptionKey],
    consumed_binding_keys: set[ExceptionKey] | None = None,
) -> tuple[list[RuleViolation], dict[str, str]]:
    remaining: list[RuleViolation] = []
    claim_exceptions: dict[str, str] = {}
    for issue in issues:
        key = ExceptionKey(rule=issue.rule_id, target=issue.target)
        waivable = issue.waivable and key in candidates
        if waivable and issue.op_kind == "binding" and consumed_binding_keys is not None:
            if key in consumed_binding_keys:
                waivable = False
            else:
                consumed_binding_keys.add(key)
        if waivable:
            used_keys.add(key)
            if issue.op_kind == "binding":
                claim_exceptions[issue.op_id] = issue.rule_id
        else:
            remaining.append(
                RuleViolation(
                    rule_id=issue.rule_id,
                    target=issue.target,
                    detail=issue.detail,
                    op_kind=issue.op_kind,
                    op_id=issue.op_id,
                )
            )
    return remaining, claim_exceptions


def resolve_bindings_with_waivers(
    anchored_bindings: Sequence[AnchoredBinding],
    candidates: Mapping[ExceptionKey, StagedException],
    used_keys: set[ExceptionKey],
) -> _ResolvedBindings:
    accepted: list[AnchoredBinding] = []
    violations: list[RuleViolation] = []
    binding_exc: dict[str, str] = {}
    consumed_binding_keys: set[ExceptionKey] = set()
    for ab in anchored_bindings:
        rem, local_exc = apply_waivers_to_doc_issues(ab.issues, candidates, used_keys, consumed_binding_keys)
        if rem:
            violations.extend(rem)
        else:
            accepted.append(ab)
            if ab.binding.claim_id in local_exc:
                binding_exc[ab.binding.claim_id] = local_exc[ab.binding.claim_id]
    return _ResolvedBindings(accepted=accepted, violations=violations, claim_exceptions=binding_exc)


def _mint_proposal_codes(
    register: FactsRegister,
    staged: StagedFactsChange,
    recomputed_pins: Sequence[tuple[Pin, ...] | None],
) -> _MintedProposals:
    scratch = FactsRegister(
        product=register.product,
        prefix=register.prefix,
        claim_prefix=register.claim_prefix,
        code_width=register.code_width,
        facts=dict(register.facts),
        retired=dict(register.retired),
        codes_meta=register.codes_meta,
    )
    applied: list[AppliedProposal] = []
    remap_map: dict[str, str] = {}
    remaps: list[SettleCodeRemap] = []
    for prop, pins in zip(staged.proposed, recomputed_pins, strict=True):
        if pins is None:
            continue
        assigned = mint_fact_code(scratch, prop.surface)
        scratch.facts[assigned] = Fact(
            code=assigned, state=FactState.FRESH, surface=prop.surface, summary=prop.summary, pins=pins
        )
        remap_map.setdefault(prop.code, assigned)
        if assigned != prop.code:
            remaps.append(SettleCodeRemap(placeholder=prop.code, code=assigned))
        applied.append(AppliedProposal(proposal=prop, code=assigned, pins=pins))
    return _MintedProposals(applied=applied, code_remap=remap_map, remaps=remaps)


def _resolve_merged_bindings(
    register: FactsRegister,
    accepted: Sequence[AnchoredBinding],
    binding_exc: Mapping[str, str],
    not_invalidated_edits: frozenset[str],
) -> tuple[list[ResolvedMergedBinding], list[SettleClaimRemap]]:
    scratch = FactsRegister(
        product=register.product,
        prefix=register.prefix,
        claim_prefix=register.claim_prefix,
        claims=dict(register.claims),
    )
    resolved: list[ResolvedMergedBinding] = []
    claim_remaps: list[SettleClaimRemap] = []
    for ab in accepted:
        b, exc_rule = ab.binding, binding_exc.get(ab.binding.claim_id)
        if b.existed_before_run and ab.resolved_existing_id is not None:
            assigned_cid = ab.resolved_existing_id
        elif b.structural and exc_rule is None:
            assigned_cid = ""
        else:
            assigned_cid = mint_claim_id(scratch)
            scratch.claims[assigned_cid] = Claim(
                claim_id=assigned_cid, page=b.page, line=ab.line, state=ClaimState.FRESH, text=ab.text
            )
            if assigned_cid != b.claim_id:
                claim_remaps.append(SettleClaimRemap(placeholder=b.claim_id, claim_id=assigned_cid))

        if b.structural:
            state = ClaimState.STRUCTURAL
        elif exc_rule == "no-fact" or not ab.final_codes:
            state = ClaimState.UNVERIFIED
        elif ab.reviewer_edited:
            state = ClaimState.UNVERIFIED_HUMAN
        elif any(c in not_invalidated_edits for c in ab.final_codes):
            state = ClaimState.STALE
        else:
            state = ClaimState.FRESH

        resolved.append(
            ResolvedMergedBinding(
                binding=b,
                assigned_claim_id=assigned_cid,
                final_codes=ab.final_codes,
                merged_line=ab.line,
                merged_end_line=ab.end_line,
                merged_text=ab.text,
                target_state=state,
                exception_rule=exc_rule,
            )
        )
    return resolved, claim_remaps


def _append_skips(skipped: list[SettleSkip], seen: set[tuple[str, str]], violations: Sequence[RuleViolation]) -> None:
    for v in violations:
        pair = (refusal_token(v.rule_id), v.target)
        if pair not in seen:
            seen.add(pair)
            skipped.append(SettleSkip(rule=pair[0], target=pair[1]))


def _resolve_applied_retirements(
    register: FactsRegister,
    staged: StagedFactsChange,
    valid_retired: set[str],
    stranded_rets: set[str],
    code_remap: Mapping[str, str],
    skipped: list[SettleSkip],
    seen_skips: set[tuple[str, str]],
) -> tuple[tuple[StagedFactRetirement, str | None], ...]:
    applied: list[tuple[StagedFactRetirement, str | None]] = []
    seen_codes: set[str] = set()
    for ret in staged.retired:
        if ret.code not in valid_retired or ret.code in stranded_rets or ret.code in seen_codes:
            continue
        seen_codes.add(ret.code)
        if ret.replaced_by is None:
            applied.append((ret, None))
            continue
        if ret.replaced_by in code_remap:
            applied.append((ret, code_remap[ret.replaced_by]))
        elif ret.replaced_by in register.facts and ret.replaced_by not in valid_retired and ret.replaced_by != ret.code:
            applied.append((ret, ret.replaced_by))
        else:
            _append_skips(
                skipped,
                seen_skips,
                [
                    RuleViolation(
                        rule_id="unknown-fact",
                        target=ret.code,
                        detail=f"{ret.code} replaced_by unresolved {ret.replaced_by}",
                    )
                ],
            )
    return tuple(applied)


def plan_settle_merged(
    workspace: FactsWorkspace, register: FactsRegister, staged: StagedFactsChange, *, diff_path: Path | None = None
) -> SettlePlan:
    fact_rep = validate_fact_operations(workspace, register, staged, is_export=False, diff_path=diff_path)
    if fact_rep.env_issues:
        raise FactsValidationError(
            "\n".join(format_refusal(fi.rule_id, fi.detail or fi.target) for fi in fact_rep.env_issues)
        )

    skipped: list[SettleSkip] = []
    seen_skips: set[tuple[str, str]] = set()
    exc_part = partition_exceptions(staged.exceptions)
    _append_skips(skipped, seen_skips, exc_part.violations)
    _append_skips(skipped, seen_skips, from_issues(fact_rep.op_issues))

    minted = _mint_proposal_codes(register, staged, fact_rep.recomputed_proposal_pins)
    applied_edits = [
        (e, pins) for e, pins in zip(staged.updating, fact_rep.recomputed_edit_pins, strict=True) if pins is not None
    ]
    valid_proposed_mapped = {ap.code for ap in minted.applied}
    valid_edited = {e.code for e, _ in applied_edits}
    valid_retired = {r.code for r in staged.retired if r.code not in fact_rep.invalid_retirements}

    doc_rep = validate_docs_operations(
        workspace,
        register,
        staged,
        is_export=False,
        is_settle=True,
        docs_base=None,
        code_remap=minted.code_remap,
        staged_proposed={p.code for p in staged.proposed} | valid_proposed_mapped,
        valid_proposed=valid_proposed_mapped,
        valid_edited=valid_edited,
        valid_retired=valid_retired,
    )
    used_keys: set[ExceptionKey] = set()
    bound = resolve_bindings_with_waivers(doc_rep.anchored_bindings, exc_part.candidates, used_keys)
    _append_skips(skipped, seen_skips, bound.violations)
    _append_skips(skipped, seen_skips, from_issues([di for di in doc_rep.issues if di.op_kind == "removal"]))

    applied_removals = tuple(r for r in staged.removed_claims if r.claim_id not in doc_rep.invalid_removals)
    valid_removal_ids = {cid for r in applied_removals if (cid := resolve_claim_id(register, r.claim_id)) is not None}
    attempted_removal_ids = {
        cid for r in staged.removed_claims if (cid := resolve_claim_id(register, r.claim_id)) is not None
    }
    valid_existing = {ab.resolved_existing_id for ab in bound.accepted if ab.resolved_existing_id is not None}
    attempted_existing = {
        ab.resolved_existing_id for ab in doc_rep.anchored_bindings if ab.resolved_existing_id is not None
    }
    touched = fact_rep.parsed_diff.touched_paths if fact_rep.parsed_diff is not None else ()
    post_issues, stranded_rets = check_post_binding_claims(
        register,
        staged,
        is_export=False,
        touched_source_paths=touched,
        valid_retired_codes=valid_retired,
        valid_existing_binding_ids=valid_existing,
        attempted_existing_binding_ids=attempted_existing,
        valid_removal_ids=valid_removal_ids,
        attempted_removal_ids=attempted_removal_ids,
    )
    _append_skips(skipped, seen_skips, from_issues(post_issues))

    applied_rets = _resolve_applied_retirements(
        register, staged, valid_retired, stranded_rets, minted.code_remap, skipped, seen_skips
    )
    applied_bindings, remapped_claims = _resolve_merged_bindings(
        register, bound.accepted, bound.claim_exceptions, fact_rep.not_invalidated_edits
    )

    docs_roots = register.scope.docs_roots if register.scope is not None else ("contents/docs",)
    touched_pages = {rb.binding.page for rb in applied_bindings} | {
        register.claims[cid].page for cid in valid_removal_ids
    }
    granted: list[StagedException] = []
    for exc in exc_part.ordered:
        key = ExceptionKey(rule=exc.rule, target=exc.target)
        if (
            exc.rule == "outside-roots"
            and exc.target in touched_pages
            and not is_page_under_docs_roots(exc.target, docs_roots)
        ):
            used_keys.add(key)
        if key in used_keys:
            granted.append(exc)
        else:
            _append_skips(
                skipped, seen_skips, [RuleViolation(rule_id="unused-exception", target=exc.target, detail=exc.target)]
            )

    return SettlePlan(
        applied_proposals=tuple(minted.applied),
        applied_edits=tuple(applied_edits),
        applied_retirements=applied_rets,
        applied_bindings=tuple(applied_bindings),
        applied_removals=applied_removals,
        remapped_codes=tuple(minted.remaps),
        remapped_claims=tuple(remapped_claims),
        granted_exceptions=tuple(granted),
        skipped=tuple(skipped),
    )
