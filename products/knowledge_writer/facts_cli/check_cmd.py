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
    load_check_register as _load_check_register,
    primary_source_repo_key as primary_source_repo_key,
    product_repo_commit,
    read_safe_source,
    read_validated_diff_text,
    record_product_commit,
    source_dir_for_repo as source_dir_for_repo,
)
from .codes import normalize_repo_key, register_lock, resolve_facts_root, save_register
from .docsmap import save_docsmap_json
from .git_io import read_text_bounded, resolve_safe_repo_path
from .graph import apply_check_bubbling
from .judge_cmd import (
    _apply_claim_verdict as _apply_claim_verdict,
    _ClaimVerdictResult as _ClaimVerdictResult,
    _try_promote_recheck_fact as _try_promote_recheck_fact,
    apply_groom_verdicts_in_memory as apply_groom_verdicts_in_memory,
    apply_judge_verdict_in_memory as apply_judge_verdict_in_memory,
    cmd_groom as cmd_groom,
    cmd_judge as cmd_judge,
)
from .mdx import MdxPiece, reconcile_human_mdx, split_mdx
from .schema import (
    CheckAction,
    CheckClaimsDelta,
    CheckFactRef,
    CheckFactsDelta,
    CheckInput,
    CheckOutput,
    CheckReachedClaim,
    CheckSymbolRef,
    ClaimState,
    Fact,
    FactsRegister,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    Pin,
    PinDeltaKind,
    ProcedureImpactHit,
    UseCaseImpactHit,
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
_DELTA_TO_FACT_STATE: dict[PinDeltaKind, FactState] = {
    PinDeltaKind.RECHECK: FactState.RECHECK,
    PinDeltaKind.STALE: FactState.STALE,
    PinDeltaKind.GONE: FactState.GONE,
    PinDeltaKind.RELOCATED: FactState.FRESH,
}
_INVALIDATED_DELTAS: tuple[PinDeltaKind, ...] = (PinDeltaKind.RECHECK, PinDeltaKind.STALE, PinDeltaKind.GONE)


@dataclass(frozen=True, kw_only=True, slots=True)
class _SinglePinEval:
    pin: Pin
    bumped_count: int
    classification: PinClassification


@dataclass(frozen=True, kw_only=True, slots=True)
class _AllFactsEval:
    tip_bumped: int
    buckets: dict[PinDeltaKind, list[CheckFactRef]]
    stale_claims: list[str]


@dataclass(frozen=True, kw_only=True, slots=True)
class _CheckRunResult:
    output: CheckOutput
    dirty: bool
    mutated_others: dict[str, FactsRegister]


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
    if record_product_commit(register, repo_key, commit):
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


def _evaluate_single_pin(pin: Pin, ctx: _CheckCtx) -> _SinglePinEval:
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
        bumped = 1 if ctx.commit and pin.commit != ctx.commit else 0
        return _SinglePinEval(pin=res.updated_pin or pin, bumped_count=bumped, classification=res)
    if res.kind == PinDeltaKind.RELOCATED:
        return _SinglePinEval(pin=res.updated_pin or pin, bumped_count=0, classification=res)
    return _SinglePinEval(pin=pin, bumped_count=0, classification=res)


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
        pin_eval = _evaluate_single_pin(fact.pins[idx], ctx)
        new_pins[idx], bumped_total = pin_eval.pin, bumped_total + pin_eval.bumped_count
        classifications.append(pin_eval.classification)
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


def _evaluate_all_facts(register: FactsRegister, ctx: _CheckCtx) -> _AllFactsEval:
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
    return _AllFactsEval(tip_bumped=tip_bumped, buckets=buckets, stale_claims=stale_claims)


def _make_repo_files_loader(
    source_dir: Path | None, repo_key: str, register: FactsRegister
) -> Callable[[], dict[str, str]]:
    cached: list[dict[str, str]] = []

    def _load() -> dict[str, str]:
        if not cached:
            cached.append(_collect_repo_files(source_dir, repo_key, register))
        return cached[0]

    return _load


def _run_check_in_memory(workspace: FactsWorkspace, register: FactsRegister, payload: CheckInput) -> _CheckRunResult:
    raw_repo = payload.repo or primary_source_repo_key(register) or ""
    repo_key = normalize_repo_key(raw_repo, register.repos) if raw_repo else ""
    commit = payload.commit or (product_repo_commit(register, repo_key) if repo_key else "")
    if raw_repo and is_docs_repo(raw_repo):
        output, dirty = _check_docs_in_memory(workspace, register, raw_repo, commit)
        return _CheckRunResult(output=output, dirty=dirty, mutated_others={})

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
        noop = CheckOutput(action=CheckAction.NOOP, tip_bumped=0, facts=CheckFactsDelta(), claims=CheckClaimsDelta())
        return _CheckRunResult(output=noop, dirty=False, mutated_others={})

    source_dir = source_dir_for_repo(workspace, repo_key) or source_dir_for_repo(workspace, raw_repo)
    ctx = _CheckCtx(
        repo_key=repo_key,
        commit=commit,
        touched_set=frozenset(active_paths),
        has_diff=parsed_diff is not None,
        source_dir=source_dir,
        excluded=excl,
        get_repo_files=_make_repo_files_loader(source_dir, repo_key, register),
        file_cache={},
        symbol_cache={},
    )
    eval_res = _evaluate_all_facts(register, ctx)
    unmapped_files, unmapped_symbols = _find_unmapped_files_and_symbols(register, active_paths, parsed_diff, ctx)
    invalidated = [ref.code for k in _INVALIDATED_DELTAS for ref in eval_res.buckets[k]]
    mutated_others: dict[str, FactsRegister] = {}
    reached_claims: tuple[CheckReachedClaim, ...] = ()
    procedures: tuple[ProcedureImpactHit, ...] = ()
    use_cases: tuple[UseCaseImpactHit, ...] = ()
    if invalidated:
        walk, mutated_others = apply_check_bubbling(
            workspace.facts_dir, register, invalidated, source_dirs=workspace.source_dirs
        )
        reached_claims, procedures, use_cases = walk.reached_claims, walk.procedures, walk.use_cases

    relocated = eval_res.buckets[PinDeltaKind.RELOCATED]
    dirty = bool(eval_res.tip_bumped or invalidated or relocated or eval_res.stale_claims or reached_claims)
    if record_product_commit(register, repo_key, commit):
        dirty = True
    has_triage = bool(invalidated or eval_res.stale_claims or reached_claims or unmapped_files or unmapped_symbols)
    action = (
        CheckAction.TRIAGE
        if has_triage
        else (CheckAction.TIP_BUMP_ONLY if (eval_res.tip_bumped or relocated) else CheckAction.NOOP)
    )
    facts_delta = CheckFactsDelta(
        recheck=tuple(eval_res.buckets[PinDeltaKind.RECHECK]),
        stale=tuple(eval_res.buckets[PinDeltaKind.STALE]),
        gone=tuple(eval_res.buckets[PinDeltaKind.GONE]),
        relocated=tuple(relocated),
    )
    out = CheckOutput(
        action=action,
        tip_bumped=eval_res.tip_bumped,
        facts=facts_delta,
        claims=CheckClaimsDelta(stale=tuple(eval_res.stale_claims), reached=reached_claims),
        unmapped_files=unmapped_files,
        unmapped_symbols=unmapped_symbols,
        procedures=procedures,
        use_cases=use_cases,
    )
    return _CheckRunResult(output=out, dirty=dirty, mutated_others=mutated_others)


def apply_check_in_memory(
    workspace: FactsWorkspace, register: FactsRegister, payload: CheckInput
) -> tuple[CheckOutput, bool]:
    res = _run_check_in_memory(workspace, register, payload)
    return res.output, res.dirty


def cmd_check(workspace: FactsWorkspace, payload: CheckInput) -> CheckOutput:
    with register_lock(workspace.facts_dir, payload.product):
        register = _load_check_register(workspace, payload.product)
        res = _run_check_in_memory(workspace, register, payload)
        if res.dirty:
            save_register(workspace.facts_dir, register)
    facts_root = resolve_facts_root(workspace.facts_dir)
    for other_reg in res.mutated_others.values():
        with register_lock(workspace.facts_dir, other_reg.product):
            save_docsmap_json(facts_root, other_reg)
    return res.output
