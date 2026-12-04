"""Claim line-shift re-anchoring and post-binding unresolved/stranded claim checks."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from .docsmap import resolve_claim_id
from .mdx import MdxPiece, find_piece_at_line
from .schema import Claim, ClaimState, FactsRegister
from .staged import StagedClaimBinding, StagedFactsChange


class LineRange(NamedTuple):
    start_line: int
    end_line: int


@dataclass(frozen=True, kw_only=True, slots=True)
class DocIssue:
    rule_id: str
    target: str
    detail: str = ""
    op_kind: str = "form"
    op_id: str = ""
    waivable: bool = False


def make_doc_issue(
    rule_id: str, target: str, *, detail: str = "", op_kind: str = "form", op_id: str = "", waivable: bool = False
) -> DocIssue:
    return DocIssue(
        rule_id=rule_id,
        target=target,
        detail=detail or target,
        op_kind=op_kind,
        op_id=op_id or target,
        waivable=waivable,
    )


def orig_claim_state(
    claim: Claim, run_id: str, is_export: bool, binding: StagedClaimBinding | None = None
) -> ClaimState:
    if is_export and claim.pending_run_id == run_id:
        return (
            claim.prev_state
            if claim.prev_state is not None
            else (binding.prev_state if binding is not None else claim.state)
        )
    return claim.state


def reanchored_claim_ranges(
    register: FactsRegister,
    staged: StagedFactsChange,
    page: str,
    pieces: Sequence[MdxPiece],
    *,
    valid_removals: Collection[str],
    rewritten: Collection[str],
) -> dict[str, LineRange]:
    """Compute current `LineRange(start_line, end_line)` for surviving claims on `page` against current `pieces`.

    Untouched claims are re-anchored by exact text match so deleting or inserting earlier paragraphs
    shifts them cleanly rather than deadlocking the vacated line numbers.
    """
    surviving = sorted(
        (c for c in register.claims.values() if c.page == page and c.claim_id not in valid_removals),
        key=lambda c: (c.line, c.claim_id),
    )
    ranges: dict[str, LineRange] = {}
    used_piece_ids: set[str] = set()

    binding_by_cid: dict[str, StagedClaimBinding] = {}
    for b in staged.bindings:
        if b.existed_before_run and b.page == page:
            if (cid := resolve_claim_id(register, b.claim_id)) is not None:
                binding_by_cid.setdefault(cid, b)

    remaining: list[Claim] = []
    for cl in surviving:
        fallback = LineRange(start_line=cl.line, end_line=cl.end_line if cl.end_line is not None else cl.line)
        if cl.claim_id in rewritten and (staged_b := binding_by_cid.get(cl.claim_id)) is not None:
            hit = find_piece_at_line(pieces, staged_b.line)
            if hit is not None and hit.piece_id not in used_piece_ids:
                used_piece_ids.add(hit.piece_id)
                ranges[cl.claim_id] = LineRange(start_line=hit.start_line, end_line=hit.end_line)
            else:
                ranges[cl.claim_id] = fallback
            continue
        at_orig = find_piece_at_line(pieces, cl.line)
        if at_orig is not None and at_orig.text == cl.text and at_orig.piece_id not in used_piece_ids:
            used_piece_ids.add(at_orig.piece_id)
            ranges[cl.claim_id] = LineRange(start_line=at_orig.start_line, end_line=at_orig.end_line)
        else:
            remaining.append(cl)

    for cl in remaining:
        cands = [p for p in pieces if p.text == cl.text and p.piece_id not in used_piece_ids]
        if cands:
            best = min(cands, key=lambda p: (abs(p.start_line - cl.line), p.start_line))
            used_piece_ids.add(best.piece_id)
            ranges[cl.claim_id] = LineRange(start_line=best.start_line, end_line=best.end_line)
        else:
            ranges[cl.claim_id] = LineRange(
                start_line=cl.line, end_line=cl.end_line if cl.end_line is not None else cl.line
            )
    return ranges


def check_post_binding_claims(
    register: FactsRegister,
    staged: StagedFactsChange,
    *,
    is_export: bool,
    touched_source_paths: Collection[str],
    valid_retired_codes: Collection[str],
    valid_existing_binding_ids: Collection[str],
    attempted_existing_binding_ids: Collection[str],
    valid_removal_ids: Collection[str],
    attempted_removal_ids: Collection[str],
) -> tuple[list[DocIssue], set[str]]:
    issues: list[DocIssue] = []
    stranded_retire_codes: set[str] = set()
    in_scope = {e.code for e in staged.updating} | {
        f.code for f in register.facts.values() if any(p.path in touched_source_paths for p in f.pins)
    }
    for claim in sorted(register.claims.values(), key=lambda c: c.claim_id):
        if orig_claim_state(claim, staged.run_id, is_export) == ClaimState.CONTRADICTED and (
            set(claim.codes) & in_scope
        ):
            if claim.claim_id not in attempted_existing_binding_ids and claim.claim_id not in attempted_removal_ids:
                issues.append(make_doc_issue("claim-unresolved", claim.claim_id))
    valid_ret_set = set(valid_retired_codes)
    for ret in staged.retired:
        if ret.code not in valid_ret_set:
            continue
        for claim in sorted(register.claims.values(), key=lambda c: c.claim_id):
            if claim.claim_id in valid_existing_binding_ids or claim.claim_id in valid_removal_ids:
                continue
            stranded = (ret.code in claim.codes and not (set(claim.codes) - valid_ret_set)) or (
                is_export and claim.claim_id in ret.unbound_claims and not claim.codes
            )
            if stranded:
                stranded_retire_codes.add(ret.code)
                issues.append(make_doc_issue("claim-stranded", claim.claim_id, op_kind="retire", op_id=ret.code))
    return issues, stranded_retire_codes
