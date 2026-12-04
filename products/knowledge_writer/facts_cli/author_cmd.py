"""Writer-owned `propose`, `edit`, `retire`, `bind`, `contest`, and `export` command handlers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from . import limits
from .bind_cmd import (
    BindBatchOutput as BindBatchOutput,
    BindDraftInput as BindDraftInput,
    BindInput as BindInput,
    BindOutput as BindOutput,
    cmd_bind as cmd_bind,
    cmd_contest as cmd_contest,
    ensure_staged_run as ensure_staged_run,
)
from .check_cmd import today_utc_iso
from .cmd_paths import (
    load_writer_register as _load_writer_register,
    read_validated_diff_text,
    source_dir_for_repo,
)
from .codes import mint_fact_code, normalize_repo_key, register_lock, retire_fact_code, save_register
from .export_cmd import cmd_export as cmd_export
from .git_io import read_text_bounded, resolve_safe_repo_path
from .rules import format_refusal
from .schema import (
    ClaimState,
    ContestInput as ContestInput,
    ContestOutput as ContestOutput,
    EditBatchOutput as EditBatchOutput,
    EditDraftInput as EditDraftInput,
    EditInput as EditInput,
    EditOutput as EditOutput,
    ExportInput as ExportInput,
    ExportOutput as ExportOutput,
    Fact,
    FactPort,
    FactsRegister,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    Pin,
    PinSpec,
    ProposeBatchOutput as ProposeBatchOutput,
    ProposeDraftInput as ProposeDraftInput,
    ProposeInput as ProposeInput,
    ProposeOutput as ProposeOutput,
    RetireInput as RetireInput,
    RetireOutput as RetireOutput,
)
from .shards import format_leaf_key
from .slicing import ParsedDiff, SymbolSlice, parse_unified_diff, quote_lies_on_added_line, slice_symbol
from .staged import StagedClaimSnapshot, StagedFactEdit, StagedFactProposal, StagedFactRetirement, StagedFactsChange
from .validate import validate_port_spec
from .validate_pins import PinSigKey

_EDIT_ALLOWED_STATES: frozenset[FactState] = frozenset(
    {FactState.RECHECK, FactState.STALE, FactState.GONE, FactState.UPDATING}
)


@dataclass(frozen=True, kw_only=True, slots=True)
class _FactBaseline:
    state: FactState
    summary: str
    pins: tuple[Pin, ...]
    ports: tuple[FactPort, ...]


def _merge_contradicted(cur: StagedFactsChange, register: FactsRegister, claim_ids: tuple[str, ...]) -> tuple[str, ...]:
    extra = [
        cid for cid in claim_ids if (cl := register.claims.get(cid)) is not None and cl.state == ClaimState.CONTRADICTED
    ]
    return tuple(dict.fromkeys((*cur.contradicted_claims, *extra)))


def _validate_ports_or_raise(ports: tuple[FactPort, ...]) -> None:
    for port in ports:
        if not validate_port_spec(port):
            raise FactsValidationError(format_refusal("port-format", f"{port.kind}:{port.direction}:{port.key}"))


def _read_symbol_at_head(workspace: FactsWorkspace, repo: str, path: str, symbol: str) -> SymbolSlice | None:
    if (source_dir := source_dir_for_repo(workspace, repo)) is None:
        return None
    full = resolve_safe_repo_path(source_dir, path)
    if not full.is_file():
        return None
    text = read_text_bounded(full, limits.MAX_SOURCE_FILE_BYTES, label=f"source {path}")
    return slice_symbol(repo, path, text, symbol)


def _slice_spec_at_head(workspace: FactsWorkspace, spec: PinSpec) -> tuple[SymbolSlice | None, str | None]:
    if source_dir_for_repo(workspace, spec.repo) is None:
        return None, format_refusal("source-present", spec.repo)
    target = f"{spec.repo}:{spec.path}#{spec.symbol}"
    if not spec.quote.strip():
        return None, format_refusal("quote-in-symbol", target)
    sliced = _read_symbol_at_head(workspace, spec.repo, spec.path, spec.symbol)
    if sliced is None or spec.quote not in sliced.text:
        return None, format_refusal("quote-in-symbol", target)
    return sliced, None


def _pin_from_spec(register: FactsRegister, spec: PinSpec, sliced: SymbolSlice) -> Pin:
    norm = normalize_repo_key(spec.repo, register.repos)
    commit = register.repos.get(norm) or register.repos.get(spec.repo) or register.code_referenced_hash or ""
    return Pin(
        repo=spec.repo,
        path=spec.path,
        symbol=spec.symbol,
        commit=commit,
        md5=sliced.md5,
        quote=spec.quote,
        start_line=sliced.start_line,
        end_line=sliced.end_line,
    )


def _live_pin_signatures(register: FactsRegister) -> dict[PinSigKey, str]:
    sigs: dict[PinSigKey, str] = {}
    for code, fact in sorted(register.facts.items()):
        if fact.state != FactState.RETIRED:
            for pin in fact.pins:
                key = PinSigKey(
                    repo=normalize_repo_key(pin.repo, register.repos),
                    path=pin.path,
                    symbol=pin.symbol,
                    quote=pin.quote,
                )
                sigs.setdefault(key, code)
    return sigs


def _verify_propose_pins(
    workspace: FactsWorkspace,
    register: FactsRegister,
    specs: tuple[PinSpec, ...],
    parsed_diff: ParsedDiff,
    live_sigs: Mapping[PinSigKey, str],
) -> tuple[Pin, ...]:
    if not specs:
        raise FactsValidationError(format_refusal("quote-in-symbol", "no pins"))
    errors, verified = [], []
    for spec in specs:
        sliced, err = _slice_spec_at_head(workspace, spec)
        if err is not None or sliced is None:
            errors.append(err or format_refusal("quote-in-symbol", f"{spec.repo}:{spec.path}#{spec.symbol}"))
            continue
        if not quote_lies_on_added_line(sliced, spec.quote, parsed_diff):
            errors.append(format_refusal("not-new", f"{spec.repo}:{spec.path}#{spec.symbol}"))
        sig = PinSigKey(
            repo=normalize_repo_key(spec.repo, register.repos), path=spec.path, symbol=spec.symbol, quote=spec.quote
        )
        if sig in live_sigs:
            errors.append(format_refusal("duplicate", f"duplicates {live_sigs[sig]}"))
        verified.append(_pin_from_spec(register, spec, sliced))
    if errors:
        raise FactsValidationError("\n".join(errors))
    return tuple(verified)


def _propose_single_fact(
    workspace: FactsWorkspace,
    register: FactsRegister,
    run_id: str,
    draft: ProposeDraftInput,
    *,
    parsed_diff: ParsedDiff,
    live_sigs: dict[PinSigKey, str],
) -> ProposeOutput:
    _validate_ports_or_raise(draft.ports)
    pins = _verify_propose_pins(workspace, register, draft.pins, parsed_diff, live_sigs)
    surf = draft.surface.lower()
    code = mint_fact_code(register, surf)
    leaf = format_leaf_key(surf, pins[0], "fact")
    register.facts[code] = Fact(
        code=code,
        state=FactState.PROPOSED,
        surface=surf,
        summary=draft.summary,
        pins=pins,
        flag=draft.flag,
        run_id=run_id,
        leaf_key=leaf,
        ports=draft.ports,
    )
    for pin in pins:
        sig = PinSigKey(
            repo=normalize_repo_key(pin.repo, register.repos), path=pin.path, symbol=pin.symbol, quote=pin.quote
        )
        live_sigs.setdefault(sig, code)
    cur = ensure_staged_run(register, run_id)
    prop = StagedFactProposal(
        code=code, surface=surf, summary=draft.summary, pins=pins, flag=draft.flag, ports=draft.ports
    )
    register.staged_runs[run_id] = replace(cur, proposed=(*cur.proposed, prop))
    return ProposeOutput(code=code, state=FactState.PROPOSED, run_id=run_id, pins=pins, ports=draft.ports)


def cmd_propose(workspace: FactsWorkspace, payload: ProposeInput) -> ProposeOutput | ProposeBatchOutput:
    for draft in payload.facts:
        _validate_ports_or_raise(draft.ports)
        for spec in draft.pins:
            if source_dir_for_repo(workspace, spec.repo) is None:
                raise FactsValidationError(format_refusal("source-present", spec.repo))
    if payload.diff_path is None:
        raise FactsValidationError(format_refusal("diff-required", payload.product))
    parsed_diff = parse_unified_diff(read_validated_diff_text(workspace, payload.diff_path))
    with register_lock(workspace.facts_dir, payload.product):
        register = _load_writer_register(workspace, payload.product)
        live_sigs = _live_pin_signatures(register)
        outputs = tuple(
            _propose_single_fact(workspace, register, payload.run_id, d, parsed_diff=parsed_diff, live_sigs=live_sigs)
            for d in payload.facts
        )
        save_register(workspace.facts_dir, register)
    return ProposeBatchOutput(facts=outputs) if payload.batch else outputs[0]


def _has_gone_pin(workspace: FactsWorkspace, pins: Sequence[Pin]) -> bool:
    return any(_read_symbol_at_head(workspace, pin.repo, pin.path, pin.symbol) is None for pin in pins)


def _verify_edit_pins(
    workspace: FactsWorkspace,
    register: FactsRegister,
    code: str,
    specs: tuple[PinSpec, ...],
    orig_pins: tuple[Pin, ...],
    parsed_diff: ParsedDiff | None,
) -> tuple[Pin, ...]:
    for repo in {*(p.repo for p in orig_pins), *(s.repo for s in specs)}:
        if source_dir_for_repo(workspace, repo) is None:
            raise FactsValidationError(format_refusal("source-present", repo))
    orig_syms = {(normalize_repo_key(p.repo, register.repos), p.path, p.symbol) for p in orig_pins}
    has_gone = _has_gone_pin(workspace, orig_pins)
    moved = [s for s in specs if (normalize_repo_key(s.repo, register.repos), s.path, s.symbol) not in orig_syms]
    if moved and not has_gone:
        raise FactsValidationError(format_refusal("moves-fact", code))
    if moved and has_gone and parsed_diff is None:
        raise FactsValidationError(format_refusal("diff-required", code))
    if not specs:
        raise FactsValidationError(format_refusal("quote-in-symbol", code))
    errors, verified = [], []
    for spec in specs:
        sliced, err = _slice_spec_at_head(workspace, spec)
        if err is not None or sliced is None:
            errors.append(err or format_refusal("quote-in-symbol", code))
            continue
        added = (normalize_repo_key(spec.repo, register.repos), spec.path, spec.symbol) not in orig_syms
        if (
            added
            and has_gone
            and parsed_diff is not None
            and not quote_lies_on_added_line(sliced, spec.quote, parsed_diff)
        ):
            errors.append(format_refusal("not-new", f"{spec.repo}:{spec.path}#{spec.symbol}"))
        verified.append(_pin_from_spec(register, spec, sliced))
    if errors:
        raise FactsValidationError("\n".join(errors))
    return tuple(verified)


def _orig_fact_baseline(fact: Fact, staged_run: object, *, match_run_id: str | None = None) -> _FactBaseline:
    if fact.state != FactState.UPDATING or (match_run_id is not None and fact.run_id != match_run_id):
        return _FactBaseline(state=fact.state, summary=fact.summary, pins=fact.pins, ports=fact.ports)
    prev = (
        next((e for e in staged_run.updating if e.code == fact.code), None)
        if isinstance(staged_run, StagedFactsChange)
        else None
    )
    return _FactBaseline(
        state=(prev.prev_state if prev is not None else None) or fact.prev_state or FactState.STALE,
        summary=(
            prev.prev_summary
            if prev is not None
            else (fact.prev_summary if fact.prev_summary is not None else fact.summary)
        ),
        pins=(prev.prev_pins if prev is not None else ()) or fact.prev_pins or fact.pins,
        ports=prev.prev_ports if prev is not None else fact.ports,
    )


def _edit_single_fact(
    workspace: FactsWorkspace,
    register: FactsRegister,
    run_id: str,
    draft: EditDraftInput,
    *,
    parsed_diff: ParsedDiff | None,
) -> EditOutput:
    if (fact := register.facts.get(draft.code)) is None:
        raise FactsValidationError(format_refusal("unknown-fact", draft.code))
    if fact.state not in _EDIT_ALLOWED_STATES or (
        fact.state == FactState.UPDATING and fact.run_id not in (None, run_id)
    ):
        raise FactsValidationError(format_refusal("not-invalidated", draft.code))
    if draft.ports is not None:
        _validate_ports_or_raise(draft.ports)
    next_ports = draft.ports if draft.ports is not None else fact.ports
    cur = ensure_staged_run(register, run_id)
    base = _orig_fact_baseline(fact, cur, match_run_id=run_id)
    specs = draft.pins or tuple(PinSpec(repo=p.repo, path=p.path, symbol=p.symbol, quote=p.quote) for p in fact.pins)
    pins = _verify_edit_pins(workspace, register, draft.code, specs, base.pins, parsed_diff)
    next_sum = draft.summary if draft.summary is not None else fact.summary
    affected = tuple(sorted(cid for cid, cl in register.claims.items() if draft.code in cl.codes))
    register.facts[draft.code] = replace(
        fact,
        state=FactState.UPDATING,
        run_id=run_id,
        prev_state=base.state,
        prev_summary=base.summary,
        prev_pins=base.pins,
        summary=next_sum,
        pins=pins,
        ports=next_ports,
    )
    edit_rec = StagedFactEdit(
        code=draft.code,
        prev_state=base.state,
        prev_summary=base.summary,
        prev_pins=base.pins,
        summary=next_sum,
        pins=pins,
        affected_claims=affected,
        ports=next_ports,
        prev_ports=base.ports,
    )
    updating = (*[e for e in cur.updating if e.code != draft.code], edit_rec)
    register.staged_runs[run_id] = replace(
        cur, updating=updating, contradicted_claims=_merge_contradicted(cur, register, affected)
    )
    return EditOutput(
        code=draft.code,
        prev_state=base.state,
        state=FactState.UPDATING,
        run_id=run_id,
        pins=pins,
        affected_claims=affected,
        ports=next_ports,
    )


def cmd_edit(workspace: FactsWorkspace, payload: EditInput) -> EditOutput | EditBatchOutput:
    parsed_diff = (
        parse_unified_diff(read_validated_diff_text(workspace, payload.diff_path)) if payload.diff_path else None
    )
    with register_lock(workspace.facts_dir, payload.product):
        register = _load_writer_register(workspace, payload.product)
        outputs = tuple(
            _edit_single_fact(workspace, register, payload.run_id, d, parsed_diff=parsed_diff) for d in payload.edits
        )
        save_register(workspace.facts_dir, register)
    return EditBatchOutput(edits=outputs) if payload.batch else outputs[0]


def _verify_symbol_absent_at_head(workspace: FactsWorkspace, code: str, orig_pins: tuple[Pin, ...]) -> None:
    if not orig_pins:
        raise FactsValidationError(format_refusal("still-supported", code))
    for pin in orig_pins:
        if source_dir_for_repo(workspace, pin.repo) is None:
            raise FactsValidationError(format_refusal("source-present", pin.repo))
        if (sl := _read_symbol_at_head(workspace, pin.repo, pin.path, pin.symbol)) is not None and pin.quote in sl.text:
            raise FactsValidationError(format_refusal("still-supported", code))


def cmd_retire(workspace: FactsWorkspace, payload: RetireInput) -> RetireOutput:
    if not payload.reason.strip():
        raise FactsValidationError(format_refusal("reason-required", payload.code))
    with register_lock(workspace.facts_dir, payload.product):
        register = _load_writer_register(workspace, payload.product)
        if (fact := register.facts.get(payload.code)) is None:
            raise FactsValidationError(format_refusal("unknown-fact", payload.code))
        if payload.replaced_by is not None and (
            payload.replaced_by == payload.code or payload.replaced_by not in register.facts
        ):
            raise FactsValidationError(format_refusal("unknown-fact", payload.replaced_by))
        staged_run = register.staged_runs.get(payload.run_id) if payload.run_id is not None else None
        base = _orig_fact_baseline(fact, staged_run)
        _verify_symbol_absent_at_head(workspace, fact.code, base.pins)
        prev_claims = tuple(
            StagedClaimSnapshot(claim_id=cid, prev_state=cl.state, prev_codes=cl.codes)
            for cid, cl in sorted(register.claims.items())
            if payload.code in cl.codes
        )
        tombstone, unbound = retire_fact_code(
            register,
            payload.code,
            reason=payload.reason,
            retired_at=today_utc_iso(),
            replaced_by=payload.replaced_by,
            run_id=payload.run_id,
        )
        if tombstone.summary != base.summary:
            register.retired[payload.code] = replace(tombstone, summary=base.summary)
        if payload.run_id is not None:
            cur = ensure_staged_run(register, payload.run_id)
            staged_ret = StagedFactRetirement(
                code=payload.code,
                prev_state=base.state,
                reason=payload.reason.strip(),
                replaced_by=payload.replaced_by,
                unbound_claims=unbound,
                prev_surface=fact.surface,
                prev_kind=fact.kind,
                prev_summary=base.summary,
                prev_pins=base.pins,
                prev_flag=fact.flag,
                prev_leaf_key=fact.leaf_key,
                prev_section_key=fact.section_key,
                prev_internal_execution=fact.internal_execution,
                prev_claims=prev_claims,
                prev_ports=base.ports,
            )
            retired = (*[r for r in cur.retired if r.code != payload.code], staged_ret)
            register.staged_runs[payload.run_id] = replace(
                cur, retired=retired, updating=tuple(e for e in cur.updating if e.code != payload.code)
            )
        save_register(workspace.facts_dir, register)
    return RetireOutput(
        code=payload.code,
        prev_state=base.state,
        state=FactState.RETIRED,
        replaced_by=payload.replaced_by,
        unbound_claims=unbound,
    )
