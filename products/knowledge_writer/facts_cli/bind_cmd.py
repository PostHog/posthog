"""Writer-owned `facts bind` command handler and staged run helper."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from . import limits
from .cmd_paths import primary_source_repo_key
from .codes import load_register, mint_claim_id, save_register
from .docsmap import (
    BindBatchOutput as BindBatchOutput,
    BindDraftInput as BindDraftInput,
    BindInput as BindInput,
    BindOutput as BindOutput,
    normalize_bind_page,
    resolve_claim_id,
)
from .git_io import read_text_bounded, resolve_safe_repo_path
from .mdx import MdxPiece, find_piece_at_line, has_substantive_text_change, split_mdx
from .rules import CONTESTABLE_RULES, format_refusal
from .schema import (
    Claim,
    ClaimState,
    ContestInput as ContestInput,
    ContestOutput as ContestOutput,
    FactsRegister,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    StagedException,
)
from .staged import StagedClaimBinding, StagedClaimRemoval, StagedFactsChange


def ensure_staged_run(register: FactsRegister, run_id: str) -> StagedFactsChange:
    existing = register.staged_runs.get(run_id)
    if isinstance(existing, StagedFactsChange):
        return existing
    primary = primary_source_repo_key(register)
    staged = StagedFactsChange(
        version=1,
        product=register.product,
        run_id=run_id,
        source_repository=register.repo_slugs.get(primary) if primary else None,
        source_commit_sha=register.repos.get(primary) if primary else None,
    )
    register.staged_runs[run_id] = staged
    return staged


def _read_page_pieces(workspace: FactsWorkspace, page: str, *, require_exists: bool) -> tuple[MdxPiece, ...]:
    safe_page = resolve_safe_repo_path(workspace.docs_dir, page)
    if not safe_page.is_file():
        if require_exists:
            raise FactsValidationError(format_refusal("line-on-page", page))
        return ()
    return split_mdx(page, read_text_bounded(safe_page, limits.MAX_MDX_FILE_BYTES, label=f"MDX page {page}"))


def _staged_removal_and_rewrite_ids(
    register: FactsRegister, cur: StagedFactsChange | None
) -> tuple[set[str], set[str]]:
    if cur is None:
        return set(), set()
    removed = {cid for r in cur.removed_claims if (cid := resolve_claim_id(register, r.claim_id)) is not None}
    rewritten = {
        cid
        for b in cur.bindings
        if b.existed_before_run
        and (cid := resolve_claim_id(register, b.claim_id)) is not None
        and register.claims[cid].text != b.text
    }
    return removed, rewritten


def _pop_claim_and_aliases(register: FactsRegister, cid: str) -> None:
    register.claims.pop(cid, None)
    for alias, target in list(register.claim_aliases.items()):
        if target == cid:
            register.claim_aliases.pop(alias, None)


def _stage_claim_removal(
    register: FactsRegister, cur: StagedFactsChange, run_id: str, cid: str, orig: Claim, why: str
) -> None:
    rem_base = tuple(
        r for r in cur.removed_claims if r.claim_id != cid and resolve_claim_id(register, r.claim_id) != cid
    )
    bind_list = tuple(b for b in cur.bindings if b.claim_id != cid and resolve_claim_id(register, b.claim_id) != cid)
    if orig.pending_run_id == run_id and orig.prev_state is None:
        _pop_claim_and_aliases(register, cid)
        register.staged_runs[run_id] = replace(cur, removed_claims=rem_base, bindings=bind_list)
        return
    orig_prev = orig.prev_state if (orig.pending_run_id == run_id and orig.prev_state is not None) else orig.state
    register.claims[cid] = replace(orig, pending_run_id=run_id, prev_state=orig_prev)
    rem_list = (*rem_base, StagedClaimRemoval(claim_id=cid, why=why))
    register.staged_runs[run_id] = replace(cur, removed_claims=rem_list, bindings=bind_list)


def _bind_removal(
    workspace: FactsWorkspace, register: FactsRegister, run_id: str | None, draft: BindDraftInput, why: str
) -> BindOutput:
    if (cid := resolve_claim_id(register, draft.claim_id or "")) is None:
        raise FactsValidationError(format_refusal("unknown-claim", draft.claim_id or ""))
    orig = register.claims[cid]
    pieces = _read_page_pieces(workspace, orig.page, require_exists=False)
    cur = ensure_staged_run(register, run_id) if run_id is not None else None
    removed_ids, rewritten_ids = _staged_removal_and_rewrite_ids(register, cur)
    removed_ids.add(cid)
    curr_copies = sum(1 for p in pieces if p.text == orig.text)
    surviving = sum(
        1
        for c in register.claims.values()
        if c.page == orig.page
        and c.text == orig.text
        and c.claim_id not in removed_ids
        and c.claim_id not in rewritten_ids
        and not (run_id is not None and c.pending_run_id == run_id and c.prev_state is None)
    )
    if curr_copies > surviving:
        raise FactsValidationError(format_refusal("removal-text-gone", cid))
    if run_id is not None and cur is not None:
        _stage_claim_removal(register, cur, run_id, cid, orig, why)
    else:
        _pop_claim_and_aliases(register, cid)
    return BindOutput(
        claim_id=cid,
        page=orig.page,
        line=orig.line,
        end_line=orig.end_line,
        state=orig.state,
        pending_run_id=run_id,
        codes=(),
        why=why,
        removed=True,
    )


def _locate_bind_piece(
    pieces: Sequence[MdxPiece], existing: Claim | None, draft: BindDraftInput, norm_page: str
) -> MdxPiece:
    if draft.line is not None:
        piece = find_piece_at_line(pieces, draft.line)
    elif existing is not None:
        at_line = find_piece_at_line(pieces, existing.line)
        piece = (
            at_line
            if (at_line is not None and at_line.text == existing.text)
            else (next((p for p in pieces if p.text == existing.text), None) or at_line)
        )
    else:
        piece = None
    if piece is None:
        target_line = draft.line if draft.line is not None else (existing.line if existing is not None else 0)
        raise FactsValidationError(format_refusal("line-on-page", f"{norm_page}:{target_line}"))
    return piece


def _resolve_new_piece_overlap(
    register: FactsRegister,
    norm_page: str,
    piece: MdxPiece,
    run_id: str | None,
    removed_ids: set[str],
    cur: StagedFactsChange | None,
) -> tuple[Claim | None, str | None]:
    for claim in register.claims.values():
        if claim.page != norm_page or claim.claim_id in removed_ids:
            continue
        end_ln = claim.end_line if claim.end_line is not None else claim.line
        if claim.line <= piece.end_line and piece.start_line <= end_ln:
            if run_id is not None and claim.pending_run_id == run_id and claim.prev_state is None:
                return claim, claim.claim_id
            raise FactsValidationError(
                format_refusal("new-on-existing-text", f"{norm_page}:{piece.start_line} overlaps {claim.claim_id}")
            )
    if cur is not None:
        for binding in cur.bindings:
            if binding.existed_before_run or binding.page != norm_page:
                continue
            b_end = binding.end_line if binding.end_line is not None else binding.line
            if binding.line <= piece.end_line and piece.start_line <= b_end:
                return None, binding.claim_id
    return None, None


def _mint_unique_claim_id(register: FactsRegister, cur: StagedFactsChange | None) -> str:
    if cur is None or not cur.bindings:
        return mint_claim_id(register)
    merged = dict(register.claims)
    for binding in cur.bindings:
        merged.setdefault(
            binding.claim_id,
            Claim(claim_id=binding.claim_id, page=binding.page, line=binding.line, state=ClaimState.UNBOUND, text=""),
        )
    scratch = FactsRegister(
        product=register.product, prefix=register.prefix, claim_prefix=register.claim_prefix, claims=merged
    )
    return mint_claim_id(scratch)


def _validate_bind_citations(register: FactsRegister, codes: tuple[str, ...], run_id: str | None) -> None:
    for code in codes:
        if code not in register.facts and code not in register.retired:
            raise FactsValidationError(format_refusal("unknown-fact", code))
        if code in register.retired:
            raise FactsValidationError(format_refusal("unreconciled-fact", code))
        fact = register.facts[code]
        if fact.state == FactState.FRESH:
            continue
        if fact.state in (FactState.PROPOSED, FactState.UPDATING) and run_id is not None and fact.run_id == run_id:
            continue
        raise FactsValidationError(format_refusal("unreconciled-fact", code))


def _check_claim_not_moved(
    register: FactsRegister,
    existing: Claim,
    pieces: Sequence[MdxPiece],
    piece: MdxPiece,
    removed_ids: set[str],
    rewritten_ids: set[str],
    run_id: str | None,
) -> None:
    if piece.text == existing.text:
        return
    curr_copies = sum(1 for p in pieces if p.text == existing.text)
    other_surviving = sum(
        1
        for c in register.claims.values()
        if c.page == existing.page
        and c.claim_id != existing.claim_id
        and c.text == existing.text
        and c.claim_id not in removed_ids
        and c.claim_id not in rewritten_ids
        and not (run_id is not None and c.pending_run_id == run_id and c.prev_state is None)
    )
    if curr_copies > other_surviving:
        raise FactsValidationError(format_refusal("claim-not-moved", existing.claim_id))


def _resolve_prior_claim_snapshot(
    existing: Claim | None, cid: str, cur: StagedFactsChange | None, run_id: str | None
) -> tuple[ClaimState, tuple[str, ...]]:
    if cur is not None:
        if (prev_b := next((b for b in cur.bindings if b.claim_id == cid), None)) is not None:
            return prev_b.prev_state, prev_b.prev_codes
        if (snap := next((s for r in cur.retired for s in r.prev_claims if s.claim_id == cid), None)) is not None:
            return snap.prev_state, snap.prev_codes
    if existing is not None:
        state = (
            existing.prev_state
            if (run_id is not None and existing.pending_run_id == run_id and existing.prev_state is not None)
            else existing.state
        )
        return state, existing.codes
    return ClaimState.UNBOUND, ()


def _compute_bind_state(existing: Claim | None, draft: BindDraftInput, run_id: str | None) -> ClaimState:
    if draft.structural:
        return ClaimState.STRUCTURAL
    if draft.prose and not draft.codes:
        return ClaimState.PROSE_BACKED
    return (existing.state if existing is not None else ClaimState.UNBOUND) if run_id is not None else ClaimState.FRESH


def _check_structural_over_facts(
    draft: BindDraftInput,
    existed_before_run: bool,
    existing: Claim | None,
    orig_prev_codes: tuple[str, ...],
    piece: MdxPiece,
    cur: StagedFactsChange | None,
    cid: str,
) -> None:
    if not (draft.structural and existed_before_run and existing is not None and orig_prev_codes):
        return
    if has_substantive_text_change(existing.text, piece.text):
        return
    if not (cur is not None and any(e.rule == "structural-over-facts" and e.target == cid for e in cur.exceptions)):
        raise FactsValidationError(format_refusal("structural-over-facts", cid))


def _persist_bound_claim(
    register: FactsRegister,
    *,
    cid: str,
    norm_page: str,
    norm_url: str,
    piece: MdxPiece,
    existing: Claim | None,
    existed_before_run: bool,
    draft: BindDraftInput,
    why: str,
    out_state: ClaimState,
    orig_prev_state: ClaimState,
    orig_prev_codes: tuple[str, ...],
    run_id: str | None,
    cur: StagedFactsChange | None,
) -> None:
    if run_id is not None and cur is not None:
        if existed_before_run and existing is not None:
            register.claims[cid] = replace(existing, pending_run_id=run_id, prev_state=orig_prev_state)
        else:
            register.claims[cid] = Claim(
                claim_id=cid,
                page=norm_page,
                line=piece.start_line,
                end_line=piece.end_line,
                state=out_state,
                text=piece.text,
                codes=draft.codes,
                prose_ref=draft.prose,
                pending_run_id=run_id,
                prev_state=None,
                heading_path=piece.heading_path,
                page_url=norm_url,
                why=why,
                rule=draft.rule,
            )
            register.claim_aliases[cid] = cid
        staged_binding = StagedClaimBinding(
            claim_id=cid,
            page=norm_page,
            line=piece.start_line,
            end_line=piece.end_line,
            prev_state=orig_prev_state,
            prev_codes=orig_prev_codes,
            codes=draft.codes,
            prose_ref=draft.prose,
            text=piece.text,
            existed_before_run=existed_before_run,
            why=why,
            structural=draft.structural,
            rule=draft.rule,
        )
        bindings = (*[b for b in cur.bindings if b.claim_id != cid], staged_binding)
        removals = tuple(r for r in cur.removed_claims if resolve_claim_id(register, r.claim_id) != cid)
        register.staged_runs[run_id] = replace(cur, bindings=bindings, removed_claims=removals)
        return
    register.claims[cid] = Claim(
        claim_id=cid,
        page=norm_page,
        line=piece.start_line,
        end_line=piece.end_line,
        state=out_state,
        text=piece.text,
        codes=draft.codes,
        prose_ref=draft.prose,
        heading_path=piece.heading_path,
        page_url=norm_url,
        why=why,
        rule=draft.rule,
    )
    register.claim_aliases[cid] = cid


def _bind_single_claim(
    workspace: FactsWorkspace, register: FactsRegister, page: str, run_id: str | None, draft: BindDraftInput
) -> BindOutput:
    if draft.why is None or not draft.why.strip():
        raise FactsValidationError(format_refusal("reason-required", draft.claim_id or f"{page}:{draft.line}"))
    why = draft.why
    if draft.removed:
        return _bind_removal(workspace, register, run_id, draft, why)

    norm_page, norm_url = normalize_bind_page(register, page)
    existing: Claim | None = None
    if draft.claim_id is not None:
        if (resolved_cid := resolve_claim_id(register, draft.claim_id)) is None:
            raise FactsValidationError(format_refusal("unknown-claim", draft.claim_id))
        existing = register.claims[resolved_cid]
        norm_page, norm_url = existing.page, existing.page_url or norm_url

    pieces = _read_page_pieces(workspace, norm_page, require_exists=True)
    piece = _locate_bind_piece(pieces, existing, draft, norm_page)
    cur = ensure_staged_run(register, run_id) if run_id is not None else None
    removed_ids, rewritten_ids = _staged_removal_and_rewrite_ids(register, cur)
    reuse_cid: str | None = None
    if draft.claim_id is None:
        existing, reuse_cid = _resolve_new_piece_overlap(register, norm_page, piece, run_id, removed_ids, cur)

    existed_before_run = existing is not None and not (
        run_id is not None and existing.pending_run_id == run_id and existing.prev_state is None
    )
    if existed_before_run and existing is not None:
        _check_claim_not_moved(register, existing, pieces, piece, removed_ids, rewritten_ids, run_id)
    _validate_bind_citations(register, draft.codes, run_id)

    cid = existing.claim_id if existing is not None else (reuse_cid or _mint_unique_claim_id(register, cur))
    orig_prev_state, orig_prev_codes = _resolve_prior_claim_snapshot(existing, cid, cur, run_id)
    _check_structural_over_facts(draft, existed_before_run, existing, orig_prev_codes, piece, cur, cid)
    out_state = _compute_bind_state(existing, draft, run_id)
    _persist_bound_claim(
        register,
        cid=cid,
        norm_page=norm_page,
        norm_url=norm_url,
        piece=piece,
        existing=existing,
        existed_before_run=existed_before_run,
        draft=draft,
        why=why,
        out_state=out_state,
        orig_prev_state=orig_prev_state,
        orig_prev_codes=orig_prev_codes,
        run_id=run_id,
        cur=cur,
    )
    return BindOutput(
        claim_id=cid,
        page=norm_page,
        line=piece.start_line,
        end_line=piece.end_line,
        state=out_state,
        pending_run_id=run_id,
        codes=draft.codes,
        prose=draft.prose,
        why=why,
        rule=draft.rule,
        removed=False,
    )


def cmd_bind(workspace: FactsWorkspace, payload: BindInput) -> BindOutput | BindBatchOutput:
    register = load_register(
        workspace.facts_dir,
        payload.product,
        include_codes=True,
        include_claims=True,
        triaged_state_json=workspace.triaged_state_json,
    )
    results = tuple(_bind_single_claim(workspace, register, payload.page, payload.run_id, d) for d in payload.bindings)
    save_register(workspace.facts_dir, register)
    return BindBatchOutput(bindings=results) if payload.batch else results[0]


def cmd_contest(workspace: FactsWorkspace, payload: ContestInput) -> ContestOutput:
    register = load_register(
        workspace.facts_dir,
        payload.product,
        include_codes=True,
        include_claims=True,
        triaged_state_json=workspace.triaged_state_json,
    )
    cur = ensure_staged_run(register, payload.run_id)
    target = (
        (resolve_claim_id(register, payload.target) or payload.target)
        if payload.rule != "outside-roots"
        else payload.target
    )
    kept = [e for e in cur.exceptions if not (e.rule == payload.rule and e.target in (payload.target, target))]
    if payload.withdraw:
        register.staged_runs[payload.run_id] = replace(cur, exceptions=tuple(kept))
        if (
            (cl := register.claims.get(target)) is not None
            and cl.pending_run_id == payload.run_id
            and cl.exception == payload.rule
        ):
            register.claims[target] = replace(cl, exception=None)
        save_register(workspace.facts_dir, register)
        return ContestOutput(run_id=payload.run_id, rule=payload.rule, target=target, why="", withdrawn=True)
    if payload.rule not in CONTESTABLE_RULES:
        raise FactsValidationError(format_refusal("cannot-waive", payload.rule))
    if not payload.why.strip():
        raise FactsValidationError(format_refusal("reason-required", target))
    next_excs = (*kept, StagedException(rule=payload.rule, target=target, why=payload.why))
    register.staged_runs[payload.run_id] = replace(cur, exceptions=next_excs)
    save_register(workspace.facts_dir, register)
    return ContestOutput(run_id=payload.run_id, rule=payload.rule, target=target, why=payload.why, withdrawn=False)
