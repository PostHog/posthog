"""Shared zero-trust 31-rule validation orchestrator and `settle --merged` planner."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .docsmap import resolve_claim_id
from .rules import format_refusal
from .schema import (
    ROLE_ALLOWED_COMMANDS,
    ROLE_FREE_COMMANDS,
    CallerRole,
    FactsRegister,
    FactsValidationError,
    FactsWorkspace,
    StagedException,
)
from .staged import StagedFactsChange
from .validate_docs import check_post_binding_claims, validate_docs_operations
from .validate_facts import (
    parse_port_flag as parse_port_flag,
    validate_fact_operations,
    validate_port_spec as validate_port_spec,
)
from .validate_settle import (
    AppliedProposal as AppliedProposal,
    ExceptionKey,
    ResolvedMergedBinding as ResolvedMergedBinding,
    RuleViolation as RuleViolation,
    SettlePlan as SettlePlan,
    apply_waivers_to_doc_issues,
    exc_violation,
    from_issues,
    partition_exceptions,
    plan_settle_merged as plan_settle_merged,
    resolve_bindings_with_waivers,
)


class ValidationMode(str, Enum):
    EXPORT = "export"
    VERIFY = "verify"
    SETTLE_MERGED = "settle_merged"


@dataclass(frozen=True, kw_only=True, slots=True)
class FormValidationResult:
    ok: bool
    violations: tuple[RuleViolation, ...]
    granted_exceptions: tuple[StagedException, ...]
    claim_exceptions: Mapping[str, str]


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
    exc_part = partition_exceptions(staged.exceptions)
    violations = list(exc_part.violations)
    used_keys: set[ExceptionKey] = set()

    fact_rep = validate_fact_operations(workspace, register, staged, is_export=is_export, diff_path=diff_path)
    violations.extend(from_issues((*fact_rep.env_issues, *fact_rep.op_issues)))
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
    bound = resolve_bindings_with_waivers(doc_rep.anchored_bindings, exc_part.candidates, used_keys)
    violations.extend(bound.violations)
    page_violations, _ = apply_waivers_to_doc_issues(
        [di for di in doc_rep.issues if di.op_kind != "binding"], exc_part.candidates, used_keys
    )
    violations.extend(page_violations)

    valid_existing = {ab.resolved_existing_id for ab in bound.accepted if ab.resolved_existing_id is not None}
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
    violations.extend(from_issues(post_issues))

    granted: list[StagedException] = []
    for exc in exc_part.ordered:
        if ExceptionKey(rule=exc.rule, target=exc.target) in used_keys:
            granted.append(exc)
        else:
            violations.append(exc_violation("unused-exception", exc))
    return FormValidationResult(
        ok=not violations,
        violations=tuple(violations),
        granted_exceptions=tuple(granted),
        claim_exceptions=bound.claim_exceptions,
    )
