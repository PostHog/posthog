"""Pure docs-base, docs-roots, piece attribution, binding, removal, and SHOULD policy validators."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from . import limits
from .docsmap import resolve_claim_id
from .git_io import read_text_bounded, resolve_safe_repo_path
from .mdx import (
    DocsBaseDiff,
    MdxPiece,
    diff_docs_against_base,
    find_piece_at_line,
    has_substantive_text_change,
    is_page_under_docs_roots,
    split_mdx,
)
from .schema import Claim, ClaimState, FactsRegister, FactState, FactsValidationError, FactsWorkspace
from .staged import StagedClaimBinding, StagedClaimRemoval, StagedFactsChange


@dataclass(frozen=True, kw_only=True, slots=True)
class DocIssue:
    rule_id: str
    target: str
    detail: str = ""
    op_kind: str = "form"
    op_id: str = ""
    waivable: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class AnchoredBinding:
    binding: StagedClaimBinding
    resolved_existing_id: str | None
    line: int
    end_line: int
    text: str
    reviewer_edited: bool
    final_codes: tuple[str, ...]
    issues: tuple[DocIssue, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class DocValidationReport:
    issues: tuple[DocIssue, ...]
    anchored_bindings: tuple[AnchoredBinding, ...]
    invalid_removals: frozenset[str]
    docs_diff: DocsBaseDiff | None
    page_pieces: Mapping[str, tuple[MdxPiece, ...]]


@dataclass(frozen=True, kw_only=True, slots=True)
class _DocsCtx:
    workspace: FactsWorkspace
    register: FactsRegister
    staged: StagedFactsChange
    is_export: bool
    is_settle: bool
    page_cache: dict[str, tuple[MdxPiece, ...]]
    staged_proposed: Collection[str]
    valid_proposed: Collection[str]
    valid_edited: Collection[str]
    valid_retired: Collection[str]


def _di(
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


def _load_page_pieces(ctx: _DocsCtx, page: str) -> tuple[MdxPiece, ...]:
    if page not in ctx.page_cache:
        try:
            full = resolve_safe_repo_path(ctx.workspace.docs_dir, page)
            text = (
                read_text_bounded(full, limits.MAX_MDX_FILE_BYTES, label=f"MDX page {page}") if full.is_file() else None
            )
        except FactsValidationError:
            text = None
        ctx.page_cache[page] = split_mdx(page, text) if text is not None else ()
    return ctx.page_cache[page]


def _rewritten_existing_ids(register: FactsRegister, staged: StagedFactsChange) -> set[str]:
    return {
        cid
        for b in staged.bindings
        if b.existed_before_run
        and (cid := resolve_claim_id(register, b.claim_id)) is not None
        and register.claims[cid].text != b.text
    }


def _orig_claim_state(
    claim: Claim, run_id: str, is_export: bool, binding: StagedClaimBinding | None = None
) -> ClaimState:
    if is_export and claim.pending_run_id == run_id:
        return (
            claim.prev_state
            if claim.prev_state is not None
            else (binding.prev_state if binding is not None else claim.state)
        )
    return claim.state


def _orig_claim_codes(
    claim: Claim, run_id: str, is_export: bool, binding: StagedClaimBinding | None = None
) -> tuple[str, ...]:
    if is_export and claim.pending_run_id == run_id and binding is not None and binding.prev_codes:
        return binding.prev_codes
    return claim.codes


def _anchor_merged_binding(
    binding: StagedClaimBinding, pieces: Sequence[MdxPiece], register: FactsRegister
) -> tuple[MdxPiece | None, bool]:
    if binding.line < 1 or not pieces:
        return None, False
    at_line = find_piece_at_line(pieces, binding.line)
    if at_line is not None and at_line.text == binding.text:
        return at_line, False
    if exact := [p for p in pieces if p.text == binding.text]:
        occupied = {
            (c.line, c.end_line if c.end_line is not None else c.line)
            for c in register.claims.values()
            if c.page == binding.page and not (binding.existed_before_run and c.claim_id == binding.claim_id)
        }
        unclaimed = [p for p in exact if not any(s <= p.end_line and p.start_line <= e for s, e in occupied)]
        return min(unclaimed or exact, key=lambda p: abs(p.start_line - binding.line)), False
    return (at_line, True) if at_line is not None else (None, False)


def _validate_removals(ctx: _DocsCtx, rewritten: set[str]) -> tuple[list[DocIssue], set[str]]:
    issues: list[DocIssue] = []
    invalid: set[str] = set()
    valid_target_ids: set[str] = set()
    resolved_pairs: list[tuple[StagedClaimRemoval, str]] = []
    for rem in ctx.staged.removed_claims:
        bad = False
        if not rem.why.strip():
            issues.append(_di("reason-required", rem.claim_id, op_kind="removal"))
            bad = True
        if (cid := resolve_claim_id(ctx.register, rem.claim_id)) is None:
            issues.append(_di("unknown-claim", rem.claim_id, op_kind="removal"))
            bad = True
        if bad or cid is None:
            invalid.add(rem.claim_id)
        else:
            valid_target_ids.add(cid)
            resolved_pairs.append((rem, cid))
    for rem, cid in resolved_pairs:
        orig = ctx.register.claims[cid]
        curr_copies = sum(1 for p in _load_page_pieces(ctx, orig.page) if p.text == orig.text)
        surviving = sum(
            1
            for c in ctx.register.claims.values()
            if c.page == orig.page
            and c.text == orig.text
            and c.claim_id not in valid_target_ids
            and c.claim_id not in rewritten
        )
        if curr_copies > surviving:
            issues.append(_di("removal-text-gone", cid, op_kind="removal", op_id=rem.claim_id))
            invalid.add(rem.claim_id)
    return issues, invalid


def _classify_cited_code(ctx: _DocsCtx, code: str) -> str | None:
    if code not in ctx.register.facts and code not in ctx.register.retired and code not in ctx.staged_proposed:
        return "unknown-fact"
    if code in ctx.register.retired or code in ctx.valid_retired:
        return "unreconciled-fact"
    if code in ctx.staged_proposed:
        return None if code in ctx.valid_proposed else "unreconciled-fact"
    fact = ctx.register.facts[code]
    if fact.state == FactState.FRESH:
        return None
    if fact.state in (FactState.PROPOSED, FactState.UPDATING):
        ok = (
            ctx.is_export
            and fact.run_id == ctx.staged.run_id
            and (code in ctx.valid_proposed or code in ctx.valid_edited)
        )
        return None if ok else "unreconciled-fact"
    return None if code in ctx.valid_edited else "unreconciled-fact"


def _check_binding_citations(
    ctx: _DocsCtx, binding: StagedClaimBinding, final_codes: tuple[str, ...]
) -> list[DocIssue]:
    seen: dict[str, str] = {}
    for code in final_codes:
        if (rule := _classify_cited_code(ctx, code)) is not None and rule not in seen:
            seen[rule] = f"{binding.claim_id} cites {code}"
    return [_di(rule, binding.claim_id, detail=detail, op_kind="binding") for rule, detail in seen.items()]


def _check_binding_claim_identity(
    ctx: _DocsCtx, binding: StagedClaimBinding, piece: MdxPiece | None, valid_removals: set[str], rewritten: set[str]
) -> tuple[str | None, list[DocIssue]]:
    if binding.existed_before_run:
        if (cid := resolve_claim_id(ctx.register, binding.claim_id)) is None:
            return None, [_di("unknown-claim", binding.claim_id, op_kind="binding")]
        orig = ctx.register.claims[cid]
        if piece is not None and piece.text != orig.text:
            curr_copies = sum(1 for p in _load_page_pieces(ctx, orig.page) if p.text == orig.text)
            other_surviving = sum(
                1
                for c in ctx.register.claims.values()
                if c.page == orig.page
                and c.claim_id != cid
                and c.text == orig.text
                and c.claim_id not in valid_removals
                and c.claim_id not in rewritten
            )
            if curr_copies > other_surviving:
                return cid, [_di("claim-not-moved", cid, op_kind="binding", op_id=binding.claim_id)]
        return cid, []

    if piece is not None:
        for claim in ctx.register.claims.values():
            if claim.page != binding.page or claim.claim_id in valid_removals:
                continue
            if ctx.is_export and claim.pending_run_id == ctx.staged.run_id and claim.claim_id == binding.claim_id:
                continue
            end_ln = claim.end_line if claim.end_line is not None else claim.line
            if claim.line <= piece.end_line and piece.start_line <= end_ln:
                return None, [
                    _di(
                        "new-on-existing-text",
                        binding.claim_id,
                        detail=f"{binding.claim_id} overlaps {claim.claim_id}",
                        op_kind="binding",
                    )
                ]
    return None, []


def _docs_roots(register: FactsRegister) -> tuple[str, ...]:
    return register.scope.docs_roots if register.scope is not None else ("contents/docs",)


def _check_binding_policies(
    ctx: _DocsCtx,
    binding: StagedClaimBinding,
    resolved_cid: str | None,
    piece: MdxPiece | None,
    final_codes: tuple[str, ...],
) -> list[DocIssue]:
    issues: list[DocIssue] = []
    if ctx.is_settle and not is_page_under_docs_roots(binding.page, _docs_roots(ctx.register)):
        issues.append(_di("outside-roots", binding.page, op_kind="page", op_id=binding.page, waivable=True))
    if not binding.structural and not final_codes:
        issues.append(
            _di("no-fact", resolved_cid or binding.claim_id, op_kind="binding", op_id=binding.claim_id, waivable=True)
        )
    if not binding.existed_before_run or resolved_cid is None or piece is None:
        return issues
    orig = ctx.register.claims[resolved_cid]
    if has_substantive_text_change(orig.text, piece.text):
        return issues
    orig_codes = _orig_claim_codes(orig, ctx.staged.run_id, ctx.is_export, binding)
    if binding.structural:
        if orig_codes:
            issues.append(
                _di("structural-over-facts", resolved_cid, op_kind="binding", op_id=binding.claim_id, waivable=True)
            )
    elif final_codes:
        orig_state = _orig_claim_state(orig, ctx.staged.run_id, ctx.is_export, binding)
        stranded = bool(orig_codes) and set(orig_codes) <= set(ctx.valid_retired)
        if orig_state in (ClaimState.STALE, ClaimState.CONTRADICTED, ClaimState.UNBOUND) or stranded:
            issues.append(
                _di("claim-unchanged", resolved_cid, op_kind="binding", op_id=binding.claim_id, waivable=True)
            )
    return issues


def _anchor_binding_piece(
    ctx: _DocsCtx, binding: StagedClaimBinding, pieces: Sequence[MdxPiece]
) -> tuple[MdxPiece | None, bool, list[DocIssue]]:
    if ctx.is_settle:
        piece, reviewer_edited = _anchor_merged_binding(binding, pieces, ctx.register)
        issues = (
            [_di("line-on-page", binding.claim_id, detail=f"{binding.page}:{binding.line}", op_kind="binding")]
            if piece is None
            else []
        )
        return piece, reviewer_edited, issues
    piece = find_piece_at_line(pieces, binding.line)
    if binding.line < 1 or piece is None:
        return (
            None,
            False,
            [_di("line-on-page", binding.claim_id, detail=f"{binding.page}:{binding.line}", op_kind="binding")],
        )
    if piece.text != binding.text:
        return (
            piece,
            False,
            [
                _di(
                    "binding-text-on-page",
                    binding.claim_id,
                    detail=f"{binding.claim_id} at {binding.page}:{binding.line}",
                    op_kind="binding",
                )
            ],
        )
    return piece, False, []


def _validate_docs_diff(
    ctx: _DocsCtx, docs_base: str | None, valid_removals: set[str], rewritten: set[str]
) -> tuple[DocsBaseDiff | None, list[DocIssue]]:
    docs_roots = _docs_roots(ctx.register)
    try:
        docs_diff = diff_docs_against_base(ctx.workspace.docs_dir, docs_base or "", docs_roots)
    except FactsValidationError as err:
        return None, [_di("docs-base-present", "docs-base", detail=str(err), op_kind="env")]

    issues: list[DocIssue] = []
    bound_existing = {
        cid
        for b in ctx.staged.bindings
        if b.existed_before_run and (cid := resolve_claim_id(ctx.register, b.claim_id)) is not None
    }
    for page, page_diff in sorted(docs_diff.pages.items()):
        if not page_diff.in_docs_roots:
            issues.append(_di("outside-roots", page, op_kind="page", waivable=True))
        page_bindings = [b for b in ctx.staged.bindings if b.page == page]
        for piece in page_diff.changed_or_new_pieces:
            if not any(piece.start_line <= b.line <= piece.end_line for b in page_bindings):
                issues.append(_di("unattributed-text", f"{page}:{piece.start_line}", op_kind="page", op_id=page))
        page_claims = sorted(
            (
                c
                for c in ctx.register.claims.values()
                if c.page == page
                and not (ctx.is_export and c.pending_run_id == ctx.staged.run_id and c.prev_state is None)
            ),
            key=lambda c: (c.line, c.claim_id),
        )
        for claim in page_claims:
            if claim.claim_id in bound_existing or claim.claim_id in valid_removals:
                continue
            curr_copies = sum(1 for p in page_diff.current_pieces if p.text == claim.text)
            surviving = sum(
                1
                for c in page_claims
                if c.text == claim.text and c.claim_id not in valid_removals and c.claim_id not in rewritten
            )
            if curr_copies < surviving:
                issues.append(
                    _di(
                        "unattributed-text",
                        claim.claim_id,
                        detail=f"{claim.claim_id} deleted from {page}",
                        op_kind="page",
                        op_id=page,
                    )
                )
    return docs_diff, issues


def validate_docs_operations(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    *,
    is_export: bool,
    is_settle: bool,
    docs_base: str | None,
    code_remap: Mapping[str, str],
    staged_proposed: Collection[str],
    valid_proposed: Collection[str],
    valid_edited: Collection[str],
    valid_retired: Collection[str],
) -> DocValidationReport:
    ctx = _DocsCtx(
        workspace=workspace,
        register=register,
        staged=staged,
        is_export=is_export,
        is_settle=is_settle,
        page_cache={},
        staged_proposed=staged_proposed,
        valid_proposed=valid_proposed,
        valid_edited=valid_edited,
        valid_retired=valid_retired,
    )
    rewritten = _rewritten_existing_ids(register, staged)
    rem_issues, invalid_removals = _validate_removals(ctx, rewritten)
    all_issues: list[DocIssue] = list(rem_issues)
    valid_removals = {
        cid
        for r in staged.removed_claims
        if r.claim_id not in invalid_removals and (cid := resolve_claim_id(register, r.claim_id)) is not None
    }

    anchored: list[AnchoredBinding] = []
    for binding in staged.bindings:
        b_issues = (
            [_di("reason-required", binding.claim_id, op_kind="binding")]
            if (binding.why is None or not binding.why.strip())
            else []
        )
        piece, reviewer_edited, anchor_issues = _anchor_binding_piece(
            ctx, binding, _load_page_pieces(ctx, binding.page)
        )
        b_issues.extend(anchor_issues)
        resolved_cid, id_issues = _check_binding_claim_identity(ctx, binding, piece, valid_removals, rewritten)
        b_issues.extend(id_issues)
        final_codes = tuple(code_remap.get(c, c) for c in binding.codes)
        b_issues.extend(_check_binding_citations(ctx, binding, final_codes))
        b_issues.extend(_check_binding_policies(ctx, binding, resolved_cid, piece, final_codes))
        all_issues.extend(b_issues)
        anchored.append(
            AnchoredBinding(
                binding=binding,
                resolved_existing_id=resolved_cid,
                line=piece.start_line if piece is not None else binding.line,
                end_line=piece.end_line if piece is not None else (binding.end_line or binding.line),
                text=piece.text if piece is not None else binding.text,
                reviewer_edited=reviewer_edited,
                final_codes=final_codes,
                issues=tuple(b_issues),
            )
        )

    docs_diff: DocsBaseDiff | None = None
    if not is_settle:
        docs_diff, diff_issues = _validate_docs_diff(ctx, docs_base, valid_removals, rewritten)
        all_issues.extend(diff_issues)
    return DocValidationReport(
        issues=tuple(all_issues),
        anchored_bindings=tuple(anchored),
        invalid_removals=frozenset(invalid_removals),
        docs_diff=docs_diff,
        page_pieces=ctx.page_cache,
    )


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
        if _orig_claim_state(claim, staged.run_id, is_export) == ClaimState.CONTRADICTED and (
            set(claim.codes) & in_scope
        ):
            if claim.claim_id not in attempted_existing_binding_ids and claim.claim_id not in attempted_removal_ids:
                issues.append(_di("claim-unresolved", claim.claim_id))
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
                issues.append(_di("claim-stranded", claim.claim_id, op_kind="retire", op_id=ret.code))
    return issues, stranded_retire_codes
