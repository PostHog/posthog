"""Judge-owned `check`, `judge`, and `groom` command handlers (with single-load batch helpers)."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from . import limits
from .cmd_paths import (
    is_docs_repo as is_docs_repo,
    is_path_in_scope,
    primary_source_repo_key as primary_source_repo_key,
    read_safe_source,
    read_validated_diff_text,
    source_dir_for_repo as source_dir_for_repo,
)
from .codes import load_register, normalize_repo_key, resolve_facts_root, save_register
from .docsmap import resolve_claim_id, save_docsmap_json
from .git_io import read_text_bounded, resolve_safe_repo_path
from .graph import apply_check_bubbling
from .mdx import MdxPiece, reconcile_human_mdx, split_mdx
from .rules import format_refusal
from .schema import (
    CheckAction,
    CheckClaimsDelta,
    CheckFactRef,
    CheckFactsDelta,
    CheckInput,
    CheckOutput,
    CheckSymbolRef,
    Claim,
    ClaimState,
    Fact,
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
    PinDeltaKind,
    VerdictKind,
)
from .slicing import (
    ParsedDiff,
    PinClassification,
    SymbolSlice,
    aggregate_pin_classifications,
    classify_pin,
    find_unmapped_symbols,
    is_excluded_source_path,
    parse_unified_diff,
    slice_symbol,
)

_UTC = timezone.utc  # noqa: UP017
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
_INVALIDATED_DELTAS: tuple[PinDeltaKind, ...] = (PinDeltaKind.RECHECK, PinDeltaKind.STALE, PinDeltaKind.GONE)


@dataclass(frozen=True, kw_only=True, slots=True)
class _CheckCtx:
    repo_key: str
    commit: str
    touched_set: frozenset[str]
    has_diff: bool
    source_dir: Path | None
    excluded: tuple[str, ...]
    get_repo_files: Callable[[], dict[str, str]]
    file_cache: dict[str, str | None]
    symbol_cache: dict[tuple[str, str], tuple[SymbolSlice, ...]]


def today_utc_iso() -> str:
    return datetime.now(_UTC).date().isoformat()


def _collect_repo_files(source_dir: Path | None, repo: str, register: FactsRegister) -> dict[str, str]:
    if source_dir is None or not source_dir.is_dir():
        return {}
    excl = register.scope.excluded_patterns if register.scope is not None else ()
    collected: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(source_dir, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_WALK_DIRS and not (base / d).is_symlink())
        for fname in sorted(filenames):
            if len(collected) >= limits.MAX_REPO_SCAN_FILES:
                return collected
            full = base / fname
            if full.is_symlink():
                continue
            rel = full.relative_to(source_dir).as_posix()
            if not is_path_in_scope(repo, rel, register) or is_excluded_source_path(repo, rel, excl):
                continue
            try:
                if full.stat().st_size <= limits.MAX_SOURCE_FILE_BYTES:
                    collected[rel] = read_text_bounded(full, limits.MAX_SOURCE_FILE_BYTES, label=f"source {rel}")
            except (OSError, UnicodeDecodeError, FactsValidationError):
                continue
    return collected


def _check_docs_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, repo: str, commit: str
) -> tuple[CheckOutput, bool]:
    prev_claims = list(register.claims.values())
    all_pieces: list[MdxPiece] = []
    for page in sorted({claim.page for claim in prev_claims}):
        safe_page = resolve_safe_repo_path(workspace.docs_dir, page)
        if safe_page.is_file():
            text = read_text_bounded(safe_page, limits.MAX_MDX_FILE_BYTES, label=f"MDX page {page}")
            all_pieces.extend(split_mdx(page, text))
    rec = reconcile_human_mdx(prev_claims, all_pieces, docs_commit=commit or None)
    for retired_cid in rec.retired_claim_ids:
        register.claims.pop(retired_cid, None)
    dirty = bool(rec.retired_claim_ids or rec.human_edited or rec.moved_cross_page)
    for reconciled in rec.reconciled_claims:
        dirty = dirty or register.claims.get(reconciled.claim_id) != reconciled
        register.claims[reconciled.claim_id] = reconciled
    repo_key = normalize_repo_key(repo, register.repos)
    if commit and register.repos.get(repo_key) != commit:
        register.repos[repo_key] = commit
        dirty = True
    unverified = tuple(c.claim_id for c in rec.reconciled_claims if c.state == ClaimState.UNVERIFIED_HUMAN)
    action = CheckAction.TRIAGE if unverified else CheckAction.NOOP
    return CheckOutput(
        action=action, tip_bumped=0, facts=CheckFactsDelta(), claims=CheckClaimsDelta(unverified_human=unverified)
    ), dirty


def _mark_claims_stale_for_fact(register: FactsRegister, fact_code: str, stale_ids: list[str]) -> None:
    seen = set(stale_ids)
    for cid, claim in sorted(register.claims.items()):
        if fact_code in claim.codes and claim.state == ClaimState.FRESH:
            register.claims[cid] = replace(claim, state=ClaimState.STALE, prev_state=ClaimState.FRESH)
            if cid not in seen:
                seen.add(cid)
                stale_ids.append(cid)


def _evaluate_single_pin(pin: Pin, ctx: _CheckCtx) -> tuple[Pin, int, PinClassification]:
    file_text = read_safe_source(ctx.source_dir, pin.path, ctx.file_cache)
    res = classify_pin(
        pin, head_commit=ctx.commit, file_text=file_text, excluded_patterns=ctx.excluded, symbol_cache=ctx.symbol_cache
    )
    if res.kind == PinDeltaKind.GONE and ctx.source_dir is not None:
        res = classify_pin(
            pin,
            head_commit=ctx.commit,
            file_text=file_text,
            repo_files=ctx.get_repo_files(),
            excluded_patterns=ctx.excluded,
            symbol_cache=ctx.symbol_cache,
        )
    if res.kind == PinDeltaKind.SAME:
        return res.updated_pin or pin, (1 if ctx.commit and pin.commit != ctx.commit else 0), res
    if res.kind == PinDeltaKind.RELOCATED:
        return res.updated_pin or pin, 0, res
    return pin, 0, res


def _pick_fact_ref(
    fact_code: str, agg: PinDeltaKind, classifications: list[PinClassification]
) -> tuple[PinDeltaKind, CheckFactRef]:
    chosen = next((c for c in classifications if c.kind == agg), None) or next(
        (c for c in classifications if c.kind != PinDeltaKind.SAME), classifications[0]
    )
    ref_pin = (chosen.updated_pin or chosen.pin) if agg == PinDeltaKind.RELOCATED else chosen.pin
    return agg, CheckFactRef(code=fact_code, repo=ref_pin.repo, path=ref_pin.path, symbol=ref_pin.symbol)


def _evaluate_fact_pins(
    register: FactsRegister, fact: Fact, ctx: _CheckCtx
) -> tuple[int, tuple[PinDeltaKind, CheckFactRef] | None]:
    repo_indices = [i for i, p in enumerate(fact.pins) if normalize_repo_key(p.repo, register.repos) == ctx.repo_key]
    if not repo_indices or (ctx.has_diff and not any(fact.pins[i].path in ctx.touched_set for i in repo_indices)):
        return 0, None
    new_pins, classifications, bumped_total = list(fact.pins), [], 0
    for idx in repo_indices:
        updated_pin, bumped, cls = _evaluate_single_pin(fact.pins[idx], ctx)
        new_pins[idx], bumped_total = updated_pin, bumped_total + bumped
        classifications.append(cls)
    agg = aggregate_pin_classifications(classifications)
    if agg in (PinDeltaKind.SAME, PinDeltaKind.RELOCATED):
        if tuple(new_pins) != fact.pins:
            register.facts[fact.code] = replace(fact, pins=tuple(new_pins))
        return (
            (bumped_total, None) if agg == PinDeltaKind.SAME else (0, _pick_fact_ref(fact.code, agg, classifications))
        )
    next_state = _DELTA_TO_FACT_STATE[agg]
    prev_state = fact.state if fact.state != next_state else fact.prev_state
    register.facts[fact.code] = replace(fact, state=next_state, prev_state=prev_state)
    return 0, _pick_fact_ref(fact.code, agg, classifications)


def _find_unmapped_files_and_symbols(
    register: FactsRegister, active_paths: list[str], parsed_diff: ParsedDiff | None, ctx: _CheckCtx
) -> tuple[tuple[str, ...], tuple[CheckSymbolRef, ...]]:
    if ctx.source_dir is None or not active_paths:
        return (), ()
    pinned_paths = {
        p.path
        for f in register.facts.values()
        if f.state != FactState.RETIRED
        for p in f.pins
        if normalize_repo_key(p.repo, register.repos) == ctx.repo_key
    }
    unmapped_files: list[str] = []
    touched_files: dict[str, str] = {}
    for rel in active_paths:
        if (text := read_safe_source(ctx.source_dir, rel, ctx.file_cache)) is not None:
            touched_files[rel] = text
            if rel not in pinned_paths:
                unmapped_files.append(rel)
    syms = (
        find_unmapped_symbols(ctx.repo_key, parsed_diff, touched_files, register.facts.values(), ctx.excluded)
        if parsed_diff is not None
        else ()
    )
    return tuple(unmapped_files), syms


def _evaluate_all_facts(
    register: FactsRegister, ctx: _CheckCtx
) -> tuple[int, dict[PinDeltaKind, list[CheckFactRef]], list[str]]:
    buckets: dict[PinDeltaKind, list[CheckFactRef]] = {k: [] for k in (*_INVALIDATED_DELTAS, PinDeltaKind.RELOCATED)}
    stale_claims: list[str] = []
    tip_bumped = 0
    for code in sorted(register.facts):
        fact = register.facts[code]
        if fact.state == FactState.RETIRED:
            continue
        bumped, delta = _evaluate_fact_pins(register, fact, ctx)
        tip_bumped += bumped
        if delta is not None:
            buckets[delta[0]].append(delta[1])
            if delta[0] in _INVALIDATED_DELTAS:
                _mark_claims_stale_for_fact(register, fact.code, stale_claims)
    return tip_bumped, buckets, stale_claims


def _run_check_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, payload: CheckInput
) -> tuple[CheckOutput, bool, dict[str, FactsRegister]]:
    raw_repo = payload.repo or primary_source_repo_key(register) or ""
    repo_key = normalize_repo_key(raw_repo, register.repos) if raw_repo else ""
    commit = payload.commit or (register.repos.get(repo_key, "") if repo_key else "")
    if raw_repo and is_docs_repo(raw_repo):
        output, dirty = _check_docs_in_memory(workspace, register, raw_repo, commit)
        return output, dirty, {}

    excl = register.scope.excluded_patterns if register.scope is not None else ()
    parsed_diff = (
        parse_unified_diff(read_validated_diff_text(workspace, payload.diff_path)) if payload.diff_path else None
    )
    active_paths = (
        [
            p
            for p in parsed_diff.touched_paths
            if is_path_in_scope(repo_key, p, register) and not is_excluded_source_path(repo_key, p, excl)
        ]
        if parsed_diff is not None
        else []
    )
    if parsed_diff is not None and parsed_diff.touched_paths and not active_paths:
        return (
            CheckOutput(action=CheckAction.NOOP, tip_bumped=0, facts=CheckFactsDelta(), claims=CheckClaimsDelta()),
            False,
            {},
        )

    source_dir = source_dir_for_repo(workspace, repo_key) or source_dir_for_repo(workspace, raw_repo)
    repo_files_box: list[dict[str, str]] = []
    ctx = _CheckCtx(
        repo_key=repo_key,
        commit=commit,
        touched_set=frozenset(active_paths),
        has_diff=parsed_diff is not None,
        source_dir=source_dir,
        excluded=excl,
        get_repo_files=lambda: (
            repo_files_box
            or [repo_files_box.append(_collect_repo_files(source_dir, repo_key, register)) or repo_files_box[0]]
        )[0],
        file_cache={},
        symbol_cache={},
    )
    tip_bumped, buckets, stale_claims = _evaluate_all_facts(register, ctx)
    unmapped_files, unmapped_symbols = _find_unmapped_files_and_symbols(register, active_paths, parsed_diff, ctx)
    invalidated = [ref.code for k in _INVALIDATED_DELTAS for ref in buckets[k]]
    mutated_others: dict[str, FactsRegister] = {}
    reached_claims, procedures, use_cases = (), (), ()
    if invalidated:
        walk, mutated_others = apply_check_bubbling(
            workspace.facts_dir, register, invalidated, source_dirs=workspace.source_dirs
        )
        reached_claims, procedures, use_cases = walk.reached_claims, walk.procedures, walk.use_cases

    dirty = bool(tip_bumped or invalidated or buckets[PinDeltaKind.RELOCATED] or stale_claims or reached_claims)
    if repo_key and commit and register.repos.get(repo_key) != commit:
        register.repos[repo_key] = commit
        dirty = True
    has_triage = bool(invalidated or stale_claims or reached_claims or unmapped_files or unmapped_symbols)
    action = (
        CheckAction.TRIAGE
        if has_triage
        else (CheckAction.TIP_BUMP_ONLY if (tip_bumped or buckets[PinDeltaKind.RELOCATED]) else CheckAction.NOOP)
    )
    facts_delta = CheckFactsDelta(
        recheck=tuple(buckets[PinDeltaKind.RECHECK]),
        stale=tuple(buckets[PinDeltaKind.STALE]),
        gone=tuple(buckets[PinDeltaKind.GONE]),
        relocated=tuple(buckets[PinDeltaKind.RELOCATED]),
    )
    out = CheckOutput(
        action=action,
        tip_bumped=tip_bumped,
        facts=facts_delta,
        claims=CheckClaimsDelta(stale=tuple(stale_claims), reached=reached_claims),
        unmapped_files=unmapped_files,
        unmapped_symbols=unmapped_symbols,
        procedures=procedures,
        use_cases=use_cases,
    )
    return out, dirty, mutated_others


def apply_check_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, payload: CheckInput
) -> tuple[CheckOutput, bool]:
    output, dirty, _ = _run_check_in_memory(workspace, register, payload)
    return output, dirty


def _load_check_register(workspace: FactsWorkspace, product: str) -> FactsRegister:
    return load_register(
        workspace.facts_dir,
        product,
        include_codes=False,
        include_claims=True,
        include_seams=False,
        triaged_state_json=workspace.triaged_state_json,
    )


def cmd_check(workspace: FactsWorkspace, payload: CheckInput) -> CheckOutput:
    register = _load_check_register(workspace, payload.product)
    output, dirty, mutated_others = _run_check_in_memory(workspace, register, payload)
    facts_root = resolve_facts_root(workspace.facts_dir)
    for other_reg in mutated_others.values():
        save_docsmap_json(facts_root, other_reg)
    if dirty:
        save_register(workspace.facts_dir, register)
    return output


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
        commit = register.repos.get(normalize_repo_key(pin.repo, register.repos)) or pin.commit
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
) -> tuple[Claim, ClaimState, ClaimState, str]:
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
    return updated, claim.state, next_state, cid


def apply_judge_verdict_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, payload: JudgeInput
) -> JudgeOutput:
    allowed = _JUDGE_CLEAR_STATES if payload.verdict == VerdictKind.CLEAR else _JUDGE_CONTRADICTED_STATES
    updated, prev_state, next_state, cid = _apply_claim_verdict(
        register, payload.claim_id, payload.verdict, payload.reason, allowed_states=allowed, command_name="judge"
    )
    refreshed = (
        tuple(code for code in updated.codes if _try_promote_recheck_fact(workspace, register, code))
        if payload.verdict == VerdictKind.CLEAR
        else ()
    )
    return JudgeOutput(
        claim_id=cid,
        page=updated.page,
        prev_state=prev_state,
        state=next_state,
        refreshed_facts=refreshed,
        reason=updated.reason or "",
    )


def cmd_judge(workspace: FactsWorkspace, payload: JudgeInput) -> JudgeOutput:
    register = _load_check_register(workspace, payload.product)
    output = apply_judge_verdict_in_memory(workspace, register, payload)
    save_register(workspace.facts_dir, register)
    return output


def apply_groom_verdicts_in_memory(register: FactsRegister, payload: GroomInput) -> tuple[GroomOutput, ...]:
    out: list[GroomOutput] = []
    for item in payload.verdicts:
        up, prev_st, next_st, cid = _apply_claim_verdict(
            register, item.claim_id, item.verdict, item.reason, allowed_states=_GROOM_STATES, command_name="groom"
        )
        out.append(GroomOutput(claim_id=cid, page=up.page, prev_state=prev_st, state=next_st, reason=up.reason or ""))
    return tuple(out)


def cmd_groom(workspace: FactsWorkspace, payload: GroomInput) -> GroomOutput | GroomBatchOutput:
    register = _load_check_register(workspace, payload.product)
    results = apply_groom_verdicts_in_memory(register, payload)
    save_register(workspace.facts_dir, register)
    return GroomBatchOutput(verdicts=results) if payload.batch else results[0]
