"""Pure zero-trust fact, port, quote, diff-position, duplicate, move, and retirement validators."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import limits
from .codes import normalize_repo_key
from .git_io import read_text_bounded, resolve_safe_repo_path
from .rules import format_refusal
from .schema import Fact, FactPort, FactsRegister, FactState, FactsValidationError, FactsWorkspace, Pin
from .slicing import ParsedDiff, SymbolSlice, parse_unified_diff, quote_lies_on_added_line, slice_symbol
from .staged import StagedFactEdit, StagedFactProposal, StagedFactRetirement, StagedFactsChange

VALID_PORT_DIRECTIONS: frozenset[str] = frozenset({"emit", "handle", "read", "write", "guard"})


@dataclass(frozen=True, kw_only=True, slots=True)
class FactIssue:
    rule_id: str
    target: str
    detail: str = ""
    op_kind: str = "form"
    op_id: str = ""
    is_env: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class FactValidationReport:
    env_issues: tuple[FactIssue, ...]
    op_issues: tuple[FactIssue, ...]
    recomputed_proposal_pins: tuple[tuple[Pin, ...] | None, ...]
    recomputed_edit_pins: tuple[tuple[Pin, ...] | None, ...]
    invalid_proposals: frozenset[str]
    invalid_edits: frozenset[str]
    not_invalidated_edits: frozenset[str]
    invalid_retirements: frozenset[str]
    parsed_diff: ParsedDiff | None


def _fi(
    rule_id: str, target: str, *, detail: str = "", op_kind: str = "form", op_id: str = "", is_env: bool = False
) -> FactIssue:
    return FactIssue(
        rule_id=rule_id, target=target, detail=detail or target, op_kind=op_kind, op_id=op_id or target, is_env=is_env
    )


def validate_port_spec(port: FactPort) -> bool:
    return (
        bool(port.kind.strip())
        and ":" not in port.kind
        and port.direction in VALID_PORT_DIRECTIONS
        and bool(port.key.strip())
    )


def parse_port_flag(raw: str) -> FactPort:
    parts = raw.split(":", 2)
    if len(parts) != 3:
        raise FactsValidationError(format_refusal("port-format", raw))
    port = FactPort(kind=parts[0], direction=parts[1], key=parts[2])
    if not validate_port_spec(port):
        raise FactsValidationError(format_refusal("port-format", raw))
    return port


def resolve_source_dir(workspace: FactsWorkspace, repo: str) -> Path | None:
    direct = workspace.source_dirs.get(repo)
    if direct is not None and direct.is_dir():
        return direct
    norm = workspace.source_dirs.get(normalize_repo_key(repo))
    return norm if norm is not None and norm.is_dir() else None


def _read_source_file(
    workspace: FactsWorkspace, repo: str, rel_path: str, cache: dict[tuple[str, str], str | None]
) -> str | None:
    key = (normalize_repo_key(repo), rel_path)
    if key not in cache:
        repo_dir = resolve_source_dir(workspace, repo)
        if repo_dir is None:
            cache[key] = None
        else:
            try:
                full = resolve_safe_repo_path(repo_dir, rel_path)
                cache[key] = (
                    read_text_bounded(full, limits.MAX_SOURCE_FILE_BYTES, label=f"source {rel_path}")
                    if full.is_file()
                    else None
                )
            except FactsValidationError:
                cache[key] = None
    return cache[key]


def _orig_pins_for_edit(register: FactsRegister, edit: StagedFactEdit, run_id: str, is_export: bool) -> tuple[Pin, ...]:
    live = register.facts.get(edit.code)
    if live is None:
        return ()
    if is_export and live.state == FactState.UPDATING and live.run_id == run_id:
        return live.prev_pins or edit.prev_pins or live.pins
    return live.pins


def _orig_pins_for_retire(
    register: FactsRegister, ret: StagedFactRetirement, run_id: str, is_export: bool
) -> tuple[Pin, ...] | None:
    if (live := register.facts.get(ret.code)) is not None:
        return live.pins
    if is_export and ret.code in register.retired and register.retired[ret.code].run_id == run_id:
        return ret.prev_pins
    return None


def _has_gone_pin(workspace: FactsWorkspace, pins: Sequence[Pin], cache: dict[tuple[str, str], str | None]) -> bool:
    for pin in pins:
        text = _read_source_file(workspace, pin.repo, pin.path, cache)
        if text is None or slice_symbol(pin.repo, pin.path, text, pin.symbol) is None:
            return True
    return False


def _collect_touched_repos(register: FactsRegister, staged: StagedFactsChange, is_export: bool) -> tuple[str, ...]:
    repos: list[str] = []
    seen: set[str] = set()
    all_pins: list[Pin] = [p for prop in staged.proposed for p in prop.pins]
    for edit in staged.updating:
        all_pins.extend((*edit.pins, *_orig_pins_for_edit(register, edit, staged.run_id, is_export)))
    for ret in staged.retired:
        all_pins.extend(_orig_pins_for_retire(register, ret, staged.run_id, is_export) or ())
    for pin in all_pins:
        if (norm := normalize_repo_key(pin.repo)) and norm not in seen:
            seen.add(norm)
            repos.append(pin.repo)
    return tuple(repos)


def _check_env_prereqs(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    parsed_diff: ParsedDiff | None,
    is_export: bool,
    file_cache: dict[tuple[str, str], str | None],
) -> list[FactIssue]:
    issues = [
        _fi("source-present", repo, op_kind="env", is_env=True)
        for repo in _collect_touched_repos(register, staged, is_export)
        if resolve_source_dir(workspace, repo) is None
    ]
    if issues or parsed_diff is not None:
        return issues
    if staged.proposed:
        return [_fi("diff-required", staged.proposed[0].code, op_kind="env", is_env=True)]
    for edit in staged.updating:
        if not (orig_pins := _orig_pins_for_edit(register, edit, staged.run_id, is_export)):
            continue
        orig_syms = {(normalize_repo_key(p.repo), p.path, p.symbol) for p in orig_pins}
        if any((normalize_repo_key(p.repo), p.path, p.symbol) not in orig_syms for p in edit.pins) and _has_gone_pin(
            workspace, orig_pins, file_cache
        ):
            return [_fi("diff-required", edit.code, op_kind="env", is_env=True)]
    return []


def _server_commit_for_pin(register: FactsRegister, pin: Pin, is_export: bool) -> str:
    norm = normalize_repo_key(pin.repo, register.repos)
    commit = register.repos.get(norm) or register.repos.get(pin.repo) or register.code_referenced_hash or ""
    return commit or (pin.commit if is_export else "")


def _recompute_pin(
    workspace: FactsWorkspace,
    register: FactsRegister,
    pin: Pin,
    is_export: bool,
    file_cache: dict[tuple[str, str], str | None],
) -> tuple[Pin | None, SymbolSlice | None]:
    if not pin.quote.strip():
        return None, None
    text = _read_source_file(workspace, pin.repo, pin.path, file_cache)
    if text is None:
        return None, None
    sliced = slice_symbol(pin.repo, pin.path, text, pin.symbol)
    if sliced is None or pin.quote not in sliced.text:
        return None, None
    recomputed = Pin(
        repo=pin.repo,
        path=pin.path,
        symbol=pin.symbol,
        commit=_server_commit_for_pin(register, pin, is_export),
        md5=sliced.md5,
        quote=pin.quote,
        start_line=sliced.start_line,
        end_line=sliced.end_line,
    )
    return recomputed, sliced


def _build_live_pin_sigs(register: FactsRegister, run_id: str, is_export: bool) -> dict[tuple[str, str, str, str], str]:
    sigs: dict[tuple[str, str, str, str], str] = {}
    for code, fact in sorted(register.facts.items()):
        if fact.state == FactState.RETIRED or (
            is_export and fact.state == FactState.PROPOSED and fact.run_id == run_id
        ):
            continue
        for pin in fact.pins:
            sigs.setdefault((normalize_repo_key(pin.repo), pin.path, pin.symbol, pin.quote), code)
    return sigs


def _check_proposal_pins(
    workspace: FactsWorkspace,
    register: FactsRegister,
    prop: StagedFactProposal,
    parsed_diff: ParsedDiff | None,
    live_sigs: Mapping[tuple[str, str, str, str], str],
    is_export: bool,
    file_cache: dict[tuple[str, str], str | None],
) -> tuple[list[FactIssue], list[Pin]]:
    quote_bad = not_new_bad = False
    dup_code: str | None = None
    recomputed: list[Pin] = []
    for pin in prop.pins:
        new_pin, sliced = _recompute_pin(workspace, register, pin, is_export, file_cache)
        if new_pin is None or sliced is None:
            quote_bad = True
            continue
        recomputed.append(new_pin)
        if parsed_diff is not None and not quote_lies_on_added_line(sliced, pin.quote, parsed_diff):
            not_new_bad = True
        sig = (normalize_repo_key(pin.repo), pin.path, pin.symbol, pin.quote)
        if dup_code is None and sig in live_sigs:
            dup_code = live_sigs[sig]
    issues: list[FactIssue] = []
    if quote_bad:
        issues.append(_fi("quote-in-symbol", prop.code, op_kind="propose"))
    if not_new_bad:
        issues.append(_fi("not-new", prop.code, op_kind="propose"))
    if dup_code is not None:
        issues.append(_fi("duplicate", prop.code, detail=f"{prop.code} duplicates {dup_code}", op_kind="propose"))
    return issues, recomputed


def _validate_proposal(
    workspace: FactsWorkspace,
    register: FactsRegister,
    prop: StagedFactProposal,
    parsed_diff: ParsedDiff | None,
    live_sigs: dict[tuple[str, str, str, str], str],
    is_export: bool,
    file_cache: dict[tuple[str, str], str | None],
) -> tuple[list[FactIssue], tuple[Pin, ...] | None]:
    issues = (
        [_fi("port-format", prop.code, op_kind="propose")]
        if any(not validate_port_spec(pt) for pt in prop.ports)
        else []
    )
    if not prop.pins:
        return [*issues, _fi("quote-in-symbol", prop.code, op_kind="propose")], None
    pin_issues, recomputed = _check_proposal_pins(
        workspace, register, prop, parsed_diff, live_sigs, is_export, file_cache
    )
    issues.extend(pin_issues)
    if issues:
        return issues, None
    for pin in recomputed:
        live_sigs.setdefault((normalize_repo_key(pin.repo), pin.path, pin.symbol, pin.quote), prop.code)
    return [], tuple(recomputed)


def _check_edit_pins(
    workspace: FactsWorkspace,
    register: FactsRegister,
    edit: StagedFactEdit,
    orig_syms: set[tuple[str, str, str]],
    has_gone: bool,
    parsed_diff: ParsedDiff | None,
    is_export: bool,
    file_cache: dict[tuple[str, str], str | None],
) -> tuple[list[FactIssue], list[Pin]]:
    quote_bad = not_new_bad = False
    recomputed: list[Pin] = []
    for pin in edit.pins:
        new_pin, sliced = _recompute_pin(workspace, register, pin, is_export, file_cache)
        if new_pin is None or sliced is None:
            quote_bad = True
            continue
        recomputed.append(new_pin)
        added_sym = (normalize_repo_key(pin.repo), pin.path, pin.symbol) not in orig_syms
        if (
            added_sym
            and has_gone
            and parsed_diff is not None
            and not quote_lies_on_added_line(sliced, pin.quote, parsed_diff)
        ):
            not_new_bad = True
    issues: list[FactIssue] = []
    if quote_bad:
        issues.append(_fi("quote-in-symbol", edit.code, op_kind="edit"))
    if not_new_bad:
        issues.append(_fi("not-new", edit.code, op_kind="edit"))
    return issues, recomputed


def _validate_edit(
    workspace: FactsWorkspace,
    register: FactsRegister,
    edit: StagedFactEdit,
    parsed_diff: ParsedDiff | None,
    run_id: str,
    is_export: bool,
    file_cache: dict[tuple[str, str], str | None],
) -> tuple[list[FactIssue], tuple[Pin, ...] | None, bool]:
    live: Fact | None = register.facts.get(edit.code)
    if live is None:
        return [_fi("unknown-fact", edit.code, op_kind="edit")], None, False
    base_state = (
        (live.prev_state or FactState.FRESH)
        if (is_export and live.state == FactState.UPDATING and live.run_id == run_id)
        else live.state
    )
    is_not_inv = base_state not in (FactState.RECHECK, FactState.STALE, FactState.GONE)
    issues: list[FactIssue] = []
    if is_not_inv:
        issues.append(_fi("not-invalidated", edit.code, op_kind="edit"))
    if any(not validate_port_spec(pt) for pt in edit.ports):
        issues.append(_fi("port-format", edit.code, op_kind="edit"))
    orig_pins = _orig_pins_for_edit(register, edit, run_id, is_export)
    orig_syms = {(normalize_repo_key(p.repo), p.path, p.symbol) for p in orig_pins}
    has_gone = _has_gone_pin(workspace, orig_pins, file_cache)
    if any((normalize_repo_key(p.repo), p.path, p.symbol) not in orig_syms for p in edit.pins) and not has_gone:
        issues.append(_fi("moves-fact", edit.code, op_kind="edit"))
    if not edit.pins:
        return [*issues, _fi("quote-in-symbol", edit.code, op_kind="edit")], None, is_not_inv
    pin_issues, recomputed = _check_edit_pins(
        workspace, register, edit, orig_syms, has_gone, parsed_diff, is_export, file_cache
    )
    issues.extend(pin_issues)
    return issues, (None if issues else tuple(recomputed)), is_not_inv


def _validate_retirement(
    workspace: FactsWorkspace,
    register: FactsRegister,
    ret: StagedFactRetirement,
    run_id: str,
    is_export: bool,
    file_cache: dict[tuple[str, str], str | None],
) -> list[FactIssue]:
    issues = [_fi("reason-required", ret.code, op_kind="retire")] if not ret.reason.strip() else []
    pins = _orig_pins_for_retire(register, ret, run_id, is_export)
    if pins is None:
        return [*issues, _fi("unknown-fact", ret.code, op_kind="retire")]
    for pin in pins:
        text = _read_source_file(workspace, pin.repo, pin.path, file_cache)
        if (
            text is not None
            and (sl := slice_symbol(pin.repo, pin.path, text, pin.symbol)) is not None
            and pin.quote in sl.text
        ):
            issues.append(_fi("still-supported", ret.code, op_kind="retire"))
            break
    return issues


def _find_unhandled_facts(
    register: FactsRegister, parsed_diff: ParsedDiff | None, handled: set[str]
) -> list[FactIssue]:
    if parsed_diff is None:
        return []
    touched = set(parsed_diff.touched_paths)
    return [
        _fi("unhandled-fact", code)
        for code, fact in sorted(register.facts.items())
        if fact.state in (FactState.STALE, FactState.GONE)
        and code not in handled
        and any(p.path in touched for p in fact.pins)
    ]


def _validate_all_edits(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    parsed_diff: ParsedDiff | None,
    is_export: bool,
    file_cache: dict[tuple[str, str], str | None],
) -> tuple[list[FactIssue], tuple[tuple[Pin, ...] | None, ...], set[str], set[str]]:
    issues: list[FactIssue] = []
    recomp: list[tuple[Pin, ...] | None] = []
    seen_codes: set[str] = set()
    invalid: set[str] = set()
    not_inv: set[str] = set()
    for edit in staged.updating:
        if edit.code in seen_codes:
            issues.append(_fi("duplicate", edit.code, detail=f"duplicate edit for {edit.code}", op_kind="edit"))
            recomp.append(None)
            continue
        seen_codes.add(edit.code)
        e_issues, e_pins, is_not_inv = _validate_edit(
            workspace, register, edit, parsed_diff, staged.run_id, is_export, file_cache
        )
        if e_issues:
            issues.extend(e_issues)
            invalid.add(edit.code)
            recomp.append(None)
            if is_not_inv:
                not_inv.add(edit.code)
        else:
            recomp.append(e_pins)
    return issues, tuple(recomp), invalid, not_inv


def validate_fact_operations(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    *,
    is_export: bool,
    diff_path: Path | None,
) -> FactValidationReport:
    parsed_diff = (
        parse_unified_diff(read_text_bounded(diff_path, limits.MAX_DIFF_FILE_BYTES, label="diff file"))
        if diff_path and diff_path.is_file()
        else None
    )
    file_cache: dict[tuple[str, str], str | None] = {}
    if env_issues := _check_env_prereqs(workspace, register, staged, parsed_diff, is_export, file_cache):
        return FactValidationReport(
            env_issues=tuple(env_issues),
            op_issues=(),
            recomputed_proposal_pins=(None,) * len(staged.proposed),
            recomputed_edit_pins=(None,) * len(staged.updating),
            invalid_proposals=frozenset(),
            invalid_edits=frozenset(),
            not_invalidated_edits=frozenset(),
            invalid_retirements=frozenset(),
            parsed_diff=parsed_diff,
        )

    op_issues: list[FactIssue] = []
    recomp_props: list[tuple[Pin, ...] | None] = []
    invalid_props: set[str] = set()
    live_sigs = _build_live_pin_sigs(register, staged.run_id, is_export)
    for prop in staged.proposed:
        p_issues, p_pins = _validate_proposal(workspace, register, prop, parsed_diff, live_sigs, is_export, file_cache)
        if p_issues:
            op_issues.extend(p_issues)
            invalid_props.add(prop.code)
            recomp_props.append(None)
        else:
            recomp_props.append(p_pins)

    e_issues, recomp_edits, invalid_edits, not_inv_edits = _validate_all_edits(
        workspace, register, staged, parsed_diff, is_export, file_cache
    )
    op_issues.extend(e_issues)
    invalid_rets: set[str] = set()
    for ret in staged.retired:
        if r_issues := _validate_retirement(workspace, register, ret, staged.run_id, is_export, file_cache):
            op_issues.extend(r_issues)
            invalid_rets.add(ret.code)

    handled = {e.code for e in staged.updating if e.code not in invalid_edits} | {
        r.code for r in staged.retired if r.code not in invalid_rets
    }
    op_issues.extend(_find_unhandled_facts(register, parsed_diff, handled))
    return FactValidationReport(
        env_issues=(),
        op_issues=tuple(op_issues),
        recomputed_proposal_pins=tuple(recomp_props),
        recomputed_edit_pins=recomp_edits,
        invalid_proposals=frozenset(invalid_props),
        invalid_edits=frozenset(invalid_edits),
        not_invalidated_edits=frozenset(not_inv_edits),
        invalid_retirements=frozenset(invalid_rets),
        parsed_diff=parsed_diff,
    )
