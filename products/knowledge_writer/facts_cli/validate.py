"""Shared zero-trust 31-rule validation orchestrator and `settle --merged` planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .codes import mint_claim_id, mint_fact_code
from .docsmap import resolve_claim_id
from .mdx import is_page_under_docs_roots
from .rules import CONTESTABLE_RULES, format_refusal, refusal_token
from .schema import (
    ROLE_ALLOWED_COMMANDS,
    ROLE_FREE_COMMANDS,
    CallerRole,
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
from .validate_facts import (
    FactIssue,
    parse_port_flag as parse_port_flag,
    validate_fact_operations,
    validate_port_spec as validate_port_spec,
)


class ValidationMode(str, Enum):
    EXPORT = "export"
    VERIFY = "verify"
    SETTLE_MERGED = "settle_merged"


@dataclass(frozen=True, kw_only=True, slots=True)
class RuleViolation:
    rule_id: str
    target: str
    detail: str = ""
    op_kind: str = "form"
    op_id: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class FormValidationResult:
    ok: bool
    violations: tuple[RuleViolation, ...]
    granted_exceptions: tuple[StagedException, ...]
    claim_exceptions: Mapping[str, str]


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
    applied_proposals: tuple[tuple[StagedFactProposal, str, tuple[Pin, ...]], ...]
    applied_edits: tuple[tuple[StagedFactEdit, tuple[Pin, ...]], ...]
    applied_retirements: tuple[tuple[StagedFactRetirement, str | None], ...]
    applied_bindings: tuple[ResolvedMergedBinding, ...]
    applied_removals: tuple[StagedClaimRemoval, ...]
    remapped_codes: tuple[SettleCodeRemap, ...]
    remapped_claims: tuple[SettleClaimRemap, ...]
    granted_exceptions: tuple[StagedException, ...]
    skipped: tuple[SettleSkip, ...]


def validate_caller_role(role: CallerRole | None, command: str) -> None:
    if role is None:
        if command not in ROLE_FREE_COMMANDS:
            raise FactsValidationError(format_refusal("role-required", command))
        return
    if command not in ROLE_ALLOWED_COMMANDS.get(role, frozenset()):
        raise FactsValidationError(format_refusal("role-not-permitted", f"{role.value} cannot run {command}"))


def raise_if_invalid(result: FormValidationResult) -> None:
    if not result.ok:
        raise FactsValidationError(
            "\n".join(format_refusal(v.rule_id, v.detail or v.target) for v in result.violations)
        )


def _from_issues(items: Sequence[FactIssue | DocIssue]) -> list[RuleViolation]:
    return [
        RuleViolation(rule_id=i.rule_id, target=i.target, detail=i.detail, op_kind=i.op_kind, op_id=i.op_id)
        for i in items
    ]


def _exc_violation(rule_id: str, exc: StagedException) -> RuleViolation:
    return RuleViolation(
        rule_id=rule_id,
        target=exc.target,
        detail=f"{exc.rule} on {exc.target}",
        op_kind="exception",
        op_id=f"{exc.rule}:{exc.target}",
    )


def _partition_exceptions(
    exceptions: Sequence[StagedException],
) -> tuple[list[RuleViolation], dict[tuple[str, str], StagedException], list[StagedException]]:
    violations: list[RuleViolation] = []
    candidates: dict[tuple[str, str], StagedException] = {}
    ordered: list[StagedException] = []
    for exc in exceptions:
        key = (exc.rule, exc.target)
        if exc.rule not in CONTESTABLE_RULES:
            violations.append(_exc_violation("cannot-waive", exc))
        elif not exc.why.strip():
            violations.append(_exc_violation("reason-required", exc))
        elif key not in candidates:
            candidates[key] = exc
            ordered.append(exc)
    return violations, candidates, ordered


def _apply_waivers_to_doc_issues(
    issues: Sequence[DocIssue],
    candidates: Mapping[tuple[str, str], StagedException],
    used_keys: set[tuple[str, str]],
    consumed_binding_keys: set[tuple[str, str]] | None = None,
) -> tuple[list[RuleViolation], dict[str, str]]:
    remaining: list[RuleViolation] = []
    claim_exceptions: dict[str, str] = {}
    for issue in issues:
        key = (issue.rule_id, issue.target)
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


def _resolve_bindings_with_waivers(
    anchored_bindings: Sequence[AnchoredBinding],
    candidates: Mapping[tuple[str, str], StagedException],
    used_keys: set[tuple[str, str]],
) -> tuple[list[AnchoredBinding], list[RuleViolation], dict[str, str]]:
    accepted: list[AnchoredBinding] = []
    violations: list[RuleViolation] = []
    binding_exc: dict[str, str] = {}
    consumed_binding_keys: set[tuple[str, str]] = set()
    for ab in anchored_bindings:
        rem, local_exc = _apply_waivers_to_doc_issues(ab.issues, candidates, used_keys, consumed_binding_keys)
        if rem:
            violations.extend(rem)
        else:
            accepted.append(ab)
            if ab.binding.claim_id in local_exc:
                binding_exc[ab.binding.claim_id] = local_exc[ab.binding.claim_id]
    return accepted, violations, binding_exc


def validate_staged_form(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    *,
    mode: ValidationMode,
    diff_path: Path | None = None,
    docs_base: str | None = None,
) -> FormValidationResult:
    is_export, is_settle = mode == ValidationMode.EXPORT, mode == ValidationMode.SETTLE_MERGED
    violations, candidates, ordered_candidates = _partition_exceptions(staged.exceptions)
    used_keys: set[tuple[str, str]] = set()

    fact_rep = validate_fact_operations(workspace, register, staged, is_export=is_export, diff_path=diff_path)
    violations.extend(_from_issues((*fact_rep.env_issues, *fact_rep.op_issues)))
    staged_proposed = {p.code for p in staged.proposed}
    valid_proposed = {
        p.code for p, pins in zip(staged.proposed, fact_rep.recomputed_proposal_pins, strict=True) if pins is not None
    }
    valid_edited = {
        e.code for e, pins in zip(staged.updating, fact_rep.recomputed_edit_pins, strict=True) if pins is not None
    }
    valid_retired = {r.code for r in staged.retired} - fact_rep.invalid_retirements

    doc_rep = validate_docs_operations(
        workspace,
        register,
        staged,
        is_export=is_export,
        is_settle=is_settle,
        docs_base=docs_base,
        code_remap={},
        staged_proposed=staged_proposed,
        valid_proposed=valid_proposed,
        valid_edited=valid_edited,
        valid_retired=valid_retired,
    )
    accepted_bindings, bind_violations, claim_exceptions = _resolve_bindings_with_waivers(
        doc_rep.anchored_bindings, candidates, used_keys
    )
    violations.extend(bind_violations)
    page_violations, _ = _apply_waivers_to_doc_issues(
        [di for di in doc_rep.issues if di.op_kind != "binding"], candidates, used_keys
    )
    violations.extend(page_violations)

    valid_existing = {ab.resolved_existing_id for ab in accepted_bindings if ab.resolved_existing_id is not None}
    attempted_existing = {
        ab.resolved_existing_id for ab in doc_rep.anchored_bindings if ab.resolved_existing_id is not None
    }
    valid_removals = {
        cid
        for r in staged.removed_claims
        if r.claim_id not in doc_rep.invalid_removals and (cid := resolve_claim_id(register, r.claim_id)) is not None
    }
    attempted_removals = {
        cid for r in staged.removed_claims if (cid := resolve_claim_id(register, r.claim_id)) is not None
    }
    touched = fact_rep.parsed_diff.touched_paths if fact_rep.parsed_diff is not None else ()
    post_issues, _ = check_post_binding_claims(
        register,
        staged,
        is_export=is_export,
        touched_source_paths=touched,
        valid_retired_codes=valid_retired,
        valid_existing_binding_ids=valid_existing,
        attempted_existing_binding_ids=attempted_existing,
        valid_removal_ids=valid_removals,
        attempted_removal_ids=attempted_removals,
    )
    violations.extend(_from_issues(post_issues))

    granted: list[StagedException] = []
    for exc in ordered_candidates:
        if (exc.rule, exc.target) in used_keys:
            granted.append(exc)
        else:
            violations.append(_exc_violation("unused-exception", exc))
    return FormValidationResult(
        ok=not violations,
        violations=tuple(violations),
        granted_exceptions=tuple(granted),
        claim_exceptions=claim_exceptions,
    )


def _mint_proposal_codes(
    register: FactsRegister,
    staged: StagedFactsChange,
    recomputed_pins: Sequence[tuple[Pin, ...] | None],
) -> tuple[list[tuple[StagedFactProposal, str, tuple[Pin, ...]]], dict[str, str], list[SettleCodeRemap]]:
    scratch = FactsRegister(
        product=register.product,
        prefix=register.prefix,
        claim_prefix=register.claim_prefix,
        code_width=register.code_width,
        facts=dict(register.facts),
        retired=dict(register.retired),
        codes_meta=register.codes_meta,
    )
    applied: list[tuple[StagedFactProposal, str, tuple[Pin, ...]]] = []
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
        applied.append((prop, assigned, pins))
    return applied, remap_map, remaps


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
    exc_violations, candidates, ordered_candidates = _partition_exceptions(staged.exceptions)
    _append_skips(skipped, seen_skips, exc_violations)
    _append_skips(skipped, seen_skips, _from_issues(fact_rep.op_issues))

    applied_props, code_remap, remapped_codes = _mint_proposal_codes(
        register, staged, fact_rep.recomputed_proposal_pins
    )
    applied_edits = [
        (e, pins) for e, pins in zip(staged.updating, fact_rep.recomputed_edit_pins, strict=True) if pins is not None
    ]
    valid_proposed_mapped = {assigned for _, assigned, _ in applied_props}
    valid_edited = {e.code for e, _ in applied_edits}
    valid_retired = {r.code for r in staged.retired if r.code not in fact_rep.invalid_retirements}

    doc_rep = validate_docs_operations(
        workspace,
        register,
        staged,
        is_export=False,
        is_settle=True,
        docs_base=None,
        code_remap=code_remap,
        staged_proposed={p.code for p in staged.proposed} | valid_proposed_mapped,
        valid_proposed=valid_proposed_mapped,
        valid_edited=valid_edited,
        valid_retired=valid_retired,
    )
    used_keys: set[tuple[str, str]] = set()
    accepted_bindings, bind_violations, binding_exc = _resolve_bindings_with_waivers(
        doc_rep.anchored_bindings, candidates, used_keys
    )
    _append_skips(skipped, seen_skips, bind_violations)
    _append_skips(skipped, seen_skips, _from_issues([di for di in doc_rep.issues if di.op_kind == "removal"]))

    applied_removals = tuple(r for r in staged.removed_claims if r.claim_id not in doc_rep.invalid_removals)
    valid_removal_ids = {cid for r in applied_removals if (cid := resolve_claim_id(register, r.claim_id)) is not None}
    attempted_removal_ids = {
        cid for r in staged.removed_claims if (cid := resolve_claim_id(register, r.claim_id)) is not None
    }
    valid_existing = {ab.resolved_existing_id for ab in accepted_bindings if ab.resolved_existing_id is not None}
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
    _append_skips(skipped, seen_skips, _from_issues(post_issues))

    applied_rets = tuple(
        (r, code_remap.get(r.replaced_by, r.replaced_by) if r.replaced_by is not None else None)
        for r in staged.retired
        if r.code in valid_retired and r.code not in stranded_rets
    )
    applied_bindings, remapped_claims = _resolve_merged_bindings(
        register, accepted_bindings, binding_exc, fact_rep.not_invalidated_edits
    )

    docs_roots = register.scope.docs_roots if register.scope is not None else ("contents/docs",)
    touched_pages = {rb.binding.page for rb in applied_bindings} | {
        register.claims[cid].page for cid in valid_removal_ids
    }
    granted: list[StagedException] = []
    for exc in ordered_candidates:
        key = (exc.rule, exc.target)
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
        applied_proposals=tuple(applied_props),
        applied_edits=tuple(applied_edits),
        applied_retirements=applied_rets,
        applied_bindings=tuple(applied_bindings),
        applied_removals=applied_removals,
        remapped_codes=tuple(remapped_codes),
        remapped_claims=tuple(remapped_claims),
        granted_exceptions=tuple(granted),
        skipped=tuple(skipped),
    )
