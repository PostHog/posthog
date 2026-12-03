"""Server-owned `facts verify` and `facts settle` command handlers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from . import limits
from .check_cmd import today_utc_iso
from .cmd_paths import (
    primary_source_repo_key,
    raise_if_staged_invalid,
    repo_root_for_workspace,
    resolve_cli_file_path,
    validate_optional_diff,
)
from .codes import append_recorded_exceptions, load_register, resolve_facts_root, save_closed_run_only, save_register
from .docsmap import normalize_bind_page, resolve_claim_id, sync_merged_page_pieces
from .git_io import load_yaml_if_exists, read_text_bounded, resolve_safe_repo_path
from .mdx import MdxPiece, find_piece_at_line, split_mdx
from .schema import (
    Claim,
    ClaimState,
    Fact,
    FactsRegister,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    RecordedException,
    RetiredTombstone,
    SettleClaimTransition,
    SettledRunRecord,
    SettleFactTransition,
    SettleInput,
    SettleOutcome,
    SettleOutput,
    SettleSkip,
    VerifyInput as VerifyInput,
    VerifyOutput as VerifyOutput,
)
from .shards import format_leaf_key
from .staged import StagedFactRetirement, StagedFactsChange, load_staged_change
from .validate import ResolvedMergedBinding, SettlePlan, ValidationMode, plan_settle_merged, validate_staged_form


def _validate_form_identity(staged: StagedFactsChange, product: str, run_id: str) -> None:
    if staged.product != product:
        raise FactsValidationError(
            f"Staged change product {staged.product!r} does not match requested product {product!r}."
        )
    if staged.run_id != run_id:
        raise FactsValidationError(
            f"Staged change run_id {staged.run_id!r} does not match requested run_id {run_id!r}."
        )


def _rewind_sandbox_facts(register: FactsRegister, run_id: str, staged_local: StagedFactsChange | None) -> None:
    leaves_raw, leaf_titles = register.codes_meta.get("leaves"), register.codes_meta.get("leafTitles")
    edits_by_code = {e.code: e for e in staged_local.updating} if staged_local is not None else {}
    for code, fact in list(register.facts.items()):
        if fact.run_id != run_id:
            continue
        if fact.state == FactState.PROPOSED:
            register.facts.pop(code, None)
            if isinstance(leaves_raw, dict):
                leaves_raw.pop(code, None)
            if isinstance(leaf_titles, dict):
                leaf_titles.pop(code, None)
        elif fact.state == FactState.UPDATING:
            prev_edit = edits_by_code.get(code)
            register.facts[code] = replace(
                fact,
                state=fact.prev_state or (prev_edit.prev_state if prev_edit is not None else FactState.STALE),
                summary=fact.prev_summary if fact.prev_summary is not None else fact.summary,
                pins=fact.prev_pins or fact.pins,
                ports=prev_edit.prev_ports if prev_edit is not None else fact.ports,
                run_id=None,
                prev_state=None,
                prev_summary=None,
                prev_pins=(),
            )


def _rewind_sandbox_retirements(
    register: FactsRegister, run_id: str, staged_local: StagedFactsChange | None
) -> set[str]:
    restored: set[str] = set()
    rets_by_code = {r.code: r for r in staged_local.retired} if staged_local is not None else {}
    for code, tomb in list(register.retired.items()):
        if tomb.run_id != run_id:
            continue
        register.retired.pop(code, None)
        if (ret := rets_by_code.get(code)) is None:
            continue
        register.facts[code] = Fact(
            code=code,
            state=ret.prev_state,
            surface=ret.prev_surface or tomb.surface,
            summary=ret.prev_summary or tomb.summary,
            pins=ret.prev_pins,
            flag=ret.prev_flag,
            kind=ret.prev_kind or tomb.kind,
            internal_execution=ret.prev_internal_execution,
            leaf_key=ret.prev_leaf_key or tomb.leaf_key,
            section_key=ret.prev_section_key,
            ports=ret.prev_ports,
        )
        for snap in ret.prev_claims:
            if (cl := register.claims.get(snap.claim_id)) is not None:
                register.claims[snap.claim_id] = replace(
                    cl, state=snap.prev_state, codes=snap.prev_codes, pending_run_id=None, prev_state=None
                )
                restored.add(snap.claim_id)
    return restored


def _rewind_same_run_sandbox_overlay(register: FactsRegister, run_id: str) -> None:
    raw_local = register.staged_runs.pop(run_id, None)
    staged_local = raw_local if isinstance(raw_local, StagedFactsChange) else None
    _rewind_sandbox_facts(register, run_id, staged_local)
    restored_claims = _rewind_sandbox_retirements(register, run_id, staged_local)
    for cid, claim in list(register.claims.items()):
        if claim.pending_run_id != run_id:
            continue
        if claim.prev_state is None and cid not in restored_claims:
            register.claims.pop(cid, None)
            for alias, target in list(register.claim_aliases.items()):
                if target == cid:
                    register.claim_aliases.pop(alias, None)
        else:
            register.claims[cid] = replace(
                claim,
                state=claim.state if cid in restored_claims else (claim.prev_state or claim.state),
                pending_run_id=None,
                prev_state=None,
            )


def _apply_planned_edits_and_proposals(
    register: FactsRegister, plan: SettlePlan, fact_transitions: list[SettleFactTransition]
) -> None:
    for edit, recomputed_pins in plan.applied_edits:
        live = register.facts[edit.code]
        ports = edit.ports if (edit.ports or edit.prev_ports) else live.ports
        register.facts[edit.code] = replace(
            live,
            state=FactState.FRESH,
            summary=edit.summary,
            pins=recomputed_pins,
            ports=ports,
            run_id=None,
            prev_state=None,
            prev_summary=None,
            prev_pins=(),
        )
        fact_transitions.append(SettleFactTransition(code=edit.code, from_state=live.state, to_state=FactState.FRESH))
    for prop, assigned_code, recomputed_pins in plan.applied_proposals:
        surf = prop.surface.lower()
        register.facts[assigned_code] = Fact(
            code=assigned_code,
            state=FactState.FRESH,
            surface=surf,
            summary=prop.summary,
            pins=recomputed_pins,
            flag=prop.flag,
            ports=prop.ports,
            leaf_key=format_leaf_key(surf, recomputed_pins[0], "fact"),
        )
        fact_transitions.append(
            SettleFactTransition(code=assigned_code, from_state=FactState.PROPOSED, to_state=FactState.FRESH)
        )


def _append_settle_skip(skipped: list[SettleSkip], rule: str, target: str) -> None:
    if not any(s.rule == rule and s.target == target for s in skipped):
        skipped.append(SettleSkip(rule=rule, target=target))


def _resolve_retirement_replacement(
    register: FactsRegister,
    ret: StagedFactRetirement,
    remapped_repl: str | None,
    skipped_proposals: set[str],
    retiring_codes: set[str],
    skipped: list[SettleSkip],
) -> tuple[bool, str | None]:
    if ret.replaced_by is None or ret.replaced_by in skipped_proposals:
        return True, None
    if (
        remapped_repl is None
        or remapped_repl == ret.code
        or remapped_repl not in register.facts
        or remapped_repl in register.retired
        or remapped_repl in retiring_codes
    ):
        _append_settle_skip(skipped, "must:unknown-fact", ret.replaced_by)
        return False, None
    return True, remapped_repl


def _apply_planned_retirements(
    register: FactsRegister,
    retirements: tuple[tuple[StagedFactRetirement, str | None], ...],
    *,
    today: str,
    rebound_or_removed: set[str],
    skipped_proposals: set[str],
    fact_transitions: list[SettleFactTransition],
    claim_transitions: list[SettleClaimTransition],
    skipped: list[SettleSkip],
) -> None:
    retiring_codes = {r.code for r, _ in retirements}
    for ret, remapped_repl in retirements:
        if ret.code not in register.facts:
            _append_settle_skip(skipped, "must:duplicate", ret.code)
            continue
        ok, resolved_repl = _resolve_retirement_replacement(
            register, ret, remapped_repl, skipped_proposals, retiring_codes, skipped
        )
        if not ok:
            continue
        live = register.facts.pop(ret.code)
        register.retired[ret.code] = RetiredTombstone(
            code=ret.code,
            surface=live.surface,
            kind=live.kind,
            summary=live.summary,
            reason=ret.reason.strip(),
            retired_at=today,
            replaced_by=resolved_repl,
            run_id=None,
            leaf_key=live.leaf_key or ret.code,
        )
        fact_transitions.append(SettleFactTransition(code=ret.code, from_state=live.state, to_state=FactState.RETIRED))
        for cid, claim in sorted(register.claims.items()):
            if ret.code not in claim.codes or cid in rebound_or_removed:
                continue
            rem_codes = tuple(c for c in claim.codes if c != ret.code)
            next_state = (
                ClaimState.UNBOUND
                if (not rem_codes and claim.prose_ref is None)
                else (ClaimState.STALE if claim.state == ClaimState.FRESH else claim.state)
            )
            register.claims[cid] = replace(claim, state=next_state, codes=rem_codes, prev_state=claim.state)
            if next_state != claim.state:
                claim_transitions.append(
                    SettleClaimTransition(claim_id=cid, from_state=claim.state, to_state=next_state)
                )


def _apply_planned_removals_and_bindings(
    register: FactsRegister, plan: SettlePlan, claim_transitions: list[SettleClaimTransition]
) -> tuple[list[str], set[str]]:
    removed_ids: list[str] = []
    removed_pages: set[str] = set()
    for rem in plan.applied_removals:
        if (cid := resolve_claim_id(register, rem.claim_id)) is None:
            continue
        if (removed_cl := register.claims.pop(cid, None)) is not None and removed_cl.page:
            removed_pages.add(removed_cl.page)
        for alias, target in list(register.claim_aliases.items()):
            if target == cid:
                register.claim_aliases.pop(alias, None)
        removed_ids.append(cid)
    for idx, rb in enumerate(plan.applied_bindings):
        _apply_single_merged_binding(register, idx, rb, claim_transitions)
    return removed_ids, removed_pages


def _apply_single_merged_binding(
    register: FactsRegister, idx: int, rb: ResolvedMergedBinding, claim_transitions: list[SettleClaimTransition]
) -> None:
    norm_page, norm_url = normalize_bind_page(register, rb.binding.page)
    if not rb.assigned_claim_id:
        slug_stem = norm_page.removeprefix("contents/docs/").removesuffix(".mdx").removesuffix(".md")
        syn_key = f"__structural__:{idx}"
        register.claims[syn_key] = Claim(
            claim_id=syn_key,
            piece_id=f"{slug_stem}#line-{rb.merged_line}",
            page=norm_page,
            line=rb.merged_line,
            end_line=rb.merged_end_line,
            state=ClaimState.STRUCTURAL,
            text=rb.merged_text,
            page_url=norm_url,
            why=rb.binding.why,
            rule=rb.binding.rule,
            exception=None,
        )
        return
    prev = register.claims.get(rb.assigned_claim_id)
    prev_state = prev.state if prev is not None else ClaimState.UNBOUND
    register.claims[rb.assigned_claim_id] = Claim(
        claim_id=rb.assigned_claim_id,
        page=norm_page,
        line=rb.merged_line,
        end_line=rb.merged_end_line,
        state=rb.target_state,
        text=rb.merged_text,
        codes=rb.final_codes,
        cross_codes=prev.cross_codes if prev is not None else (),
        prose_ref=rb.binding.prose_ref,
        heading_path=prev.heading_path if prev is not None else "",
        page_url=prev.page_url if (prev is not None and prev.page_url) else norm_url,
        piece_id=prev.piece_id if prev is not None else "",
        why=rb.binding.why,
        rule=rb.binding.rule,
        exception=rb.exception_rule,
    )
    register.claim_aliases[rb.assigned_claim_id] = rb.assigned_claim_id
    claim_transitions.append(
        SettleClaimTransition(claim_id=rb.assigned_claim_id, from_state=prev_state, to_state=rb.target_state)
    )


def _reanchor_surviving_claims(
    register: FactsRegister, norm_page: str, merged_pieces: Sequence[MdxPiece], applied_claim_ids: set[str]
) -> None:
    page_claims = [
        c for cid, c in sorted(register.claims.items()) if c.page == norm_page and not cid.startswith("__structural__:")
    ]
    occupied: list[tuple[int, int]] = []
    shifted: list[Claim] = []
    for cl in page_claims:
        at_line = find_piece_at_line(merged_pieces, cl.line)
        if cl.claim_id in applied_claim_ids or (at_line is not None and at_line.text == cl.text):
            occupied.append((cl.line, cl.end_line if cl.end_line is not None else cl.line))
        else:
            shifted.append(cl)
    for cl in shifted:
        cands = [
            p
            for p in merged_pieces
            if p.text == cl.text and not any(s <= p.end_line and p.start_line <= e for s, e in occupied)
        ]
        if cands:
            best = min(cands, key=lambda p: abs(p.start_line - cl.line))
            register.claims[cl.claim_id] = replace(
                cl, line=best.start_line, end_line=best.end_line, heading_path=best.heading_path
            )
            occupied.append((best.start_line, best.end_line))


def _sync_merged_pages(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    removed_pages: set[str],
    applied_claim_ids: set[str],
) -> None:
    touched_pages = {b.page for b in staged.bindings if b.page} | removed_pages
    for raw_page in sorted(touched_pages):
        norm_page, _ = normalize_bind_page(register, raw_page)
        try:
            safe_page = resolve_safe_repo_path(workspace.docs_dir, norm_page)
        except FactsValidationError:
            continue
        if not safe_page.is_file():
            continue
        merged_pieces = split_mdx(
            norm_page, read_text_bounded(safe_page, limits.MAX_MDX_FILE_BYTES, label=f"MDX page {norm_page}")
        )
        _reanchor_surviving_claims(register, norm_page, merged_pieces, applied_claim_ids)
        sync_merged_page_pieces(register, norm_page, merged_pieces)


def cmd_verify(workspace: FactsWorkspace, payload: VerifyInput) -> VerifyOutput:
    repo_root = repo_root_for_workspace(workspace)
    staged_path = resolve_cli_file_path(
        payload.staged_path, repo_root=repo_root, allow_existing_local=True, must_exist=True, label="staged change"
    )
    staged = load_staged_change(staged_path)
    _validate_form_identity(staged, payload.product, payload.run_id)
    resolved_diff = validate_optional_diff(workspace, payload.diff_path)
    register = load_register(
        workspace.facts_dir,
        payload.product,
        include_codes=True,
        include_claims=True,
        triaged_state_json=workspace.triaged_state_json,
    )
    _rewind_same_run_sandbox_overlay(register, payload.run_id)
    result = validate_staged_form(
        workspace, register, staged, mode=ValidationMode.VERIFY, diff_path=resolved_diff, docs_base=payload.docs_base
    )
    raise_if_staged_invalid(result, register, staged)
    return VerifyOutput(run_id=payload.run_id, ok=True, exceptions=result.granted_exceptions)


def _settle_closed(workspace: FactsWorkspace, payload: SettleInput) -> SettleOutput:
    codes_file = resolve_facts_root(workspace.facts_dir) / "data" / f"{payload.product}.codes.yml"
    codes_raw = load_yaml_if_exists(codes_file, limits.MAX_YAML_FILE_BYTES, label=codes_file.name)
    settled_map = codes_raw.get("settledRuns") if isinstance(codes_raw, Mapping) else None
    if isinstance(settled_map, Mapping) and payload.run_id in settled_map:
        raise FactsValidationError(f"Run {payload.run_id!r} has already been settled.")
    save_closed_run_only(
        workspace.facts_dir,
        payload.product,
        SettledRunRecord(
            run_id=payload.run_id, pr=payload.pr_number, outcome=SettleOutcome.CLOSED, settled_at=today_utc_iso()
        ),
    )
    return SettleOutput(
        run_id=payload.run_id,
        pr=payload.pr_number,
        outcome=SettleOutcome.CLOSED,
        facts=(),
        claims=(),
        code_referenced_hash=None,
    )


def _skipped_proposal_codes(staged: StagedFactsChange, plan: SettlePlan) -> set[str]:
    return {p.code for p in staged.proposed} - {p.code for p, _, _ in plan.applied_proposals}


def cmd_settle(workspace: FactsWorkspace, payload: SettleInput) -> SettleOutput:
    if payload.pr_number <= 0:
        raise FactsValidationError("PR number must be a positive integer.")
    repo_root = repo_root_for_workspace(workspace)
    staged_path = resolve_cli_file_path(
        payload.staged_path, repo_root=repo_root, allow_existing_local=True, must_exist=True, label="staged change"
    )
    staged = load_staged_change(staged_path)
    _validate_form_identity(staged, payload.product, payload.run_id)
    if payload.outcome == SettleOutcome.CLOSED:
        return _settle_closed(workspace, payload)

    resolved_diff = validate_optional_diff(workspace, payload.diff_path)
    register = load_register(
        workspace.facts_dir,
        payload.product,
        include_codes=True,
        include_claims=True,
        triaged_state_json=workspace.triaged_state_json,
    )
    if payload.run_id in register.settled_runs:
        raise FactsValidationError(f"Run {payload.run_id!r} has already been settled.")
    _rewind_same_run_sandbox_overlay(register, payload.run_id)

    plan = plan_settle_merged(workspace, register, staged, diff_path=resolved_diff)
    today = today_utc_iso()
    fact_transitions: list[SettleFactTransition] = []
    claim_transitions: list[SettleClaimTransition] = []
    _apply_planned_edits_and_proposals(register, plan, fact_transitions)
    applied_claim_ids = {rb.assigned_claim_id for rb in plan.applied_bindings if rb.assigned_claim_id}
    rebound_or_removed = applied_claim_ids | {
        cid for r in plan.applied_removals if (cid := resolve_claim_id(register, r.claim_id)) is not None
    }
    skipped = list(plan.skipped)
    _apply_planned_retirements(
        register,
        plan.applied_retirements,
        today=today,
        rebound_or_removed=rebound_or_removed,
        skipped_proposals=_skipped_proposal_codes(staged, plan),
        fact_transitions=fact_transitions,
        claim_transitions=claim_transitions,
        skipped=skipped,
    )
    removed_ids, removed_pages = _apply_planned_removals_and_bindings(register, plan, claim_transitions)
    _sync_merged_pages(workspace, register, staged, removed_pages, applied_claim_ids)

    append_recorded_exceptions(
        register,
        tuple(
            RecordedException(
                run_id=payload.run_id, pr=payload.pr_number, rule=e.rule, target=e.target, why=e.why, date=today
            )
            for e in plan.granted_exceptions
        ),
    )
    primary_key = primary_source_repo_key(register)
    code_ref_hash = register.repos.get(primary_key) if primary_key else register.code_referenced_hash
    register.code_referenced_hash = code_ref_hash
    register.settled_runs[payload.run_id] = SettledRunRecord(
        run_id=payload.run_id, pr=payload.pr_number, outcome=SettleOutcome.MERGED, settled_at=today
    )
    register.staged_runs.clear()
    save_register(workspace.facts_dir, register)
    return SettleOutput(
        run_id=payload.run_id,
        pr=payload.pr_number,
        outcome=SettleOutcome.MERGED,
        facts=tuple(fact_transitions),
        claims=tuple(claim_transitions),
        code_referenced_hash=code_ref_hash,
        remapped=plan.remapped_codes,
        removed_claims=tuple(removed_ids),
        remapped_claims=plan.remapped_claims,
        exceptions=plan.granted_exceptions,
        skipped=tuple(skipped),
    )
