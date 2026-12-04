"""Pure zero-trust fact, port, quote, diff-position, duplicate, move, and retirement validators."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import limits
from .codes import normalize_repo_key
from .git_io import read_text_bounded
from .schema import Fact, FactsRegister, FactState, FactsValidationError, FactsWorkspace, Pin
from .slicing import ParsedDiff, parse_unified_diff, quote_lies_on_added_line
from .staged import StagedFactEdit, StagedFactProposal, StagedFactRetirement, StagedFactsChange
from .validate_pins import (
    VALID_PORT_DIRECTIONS as VALID_PORT_DIRECTIONS,
    PinSigKey as PinSigKey,
    SourceFileRead,
    build_live_pin_sigs as _build_live_pin_sigs,
    collect_touched_repos as _collect_touched_repos,
    has_gone_pin,
    orig_pins_for_edit as _orig_pins_for_edit,
    orig_pins_for_retire as _orig_pins_for_retire,
    parse_port_flag as parse_port_flag,
    recompute_pin,
    resolve_source_dir as resolve_source_dir,
    slice_pin_source,
    validate_port_spec as validate_port_spec,
)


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


@dataclass(frozen=True, kw_only=True, slots=True)
class _EditValidation:
    issues: list[FactIssue]
    pins: tuple[Pin, ...] | None
    is_not_invalidated: bool


@dataclass(frozen=True, kw_only=True, slots=True)
class _AllEditsValidation:
    issues: list[FactIssue]
    recomputed_pins: tuple[tuple[Pin, ...] | None, ...]
    invalid_codes: set[str]
    not_invalidated_codes: set[str]
    seen_codes: set[str]


def _fi(
    rule_id: str, target: str, *, detail: str = "", op_kind: str = "form", op_id: str = "", is_env: bool = False
) -> FactIssue:
    return FactIssue(
        rule_id=rule_id, target=target, detail=detail or target, op_kind=op_kind, op_id=op_id or target, is_env=is_env
    )


def _check_env_prereqs(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    parsed_diff: ParsedDiff | None,
    is_export: bool,
    file_cache: dict[tuple[str, str], SourceFileRead],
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
        if any((normalize_repo_key(p.repo), p.path, p.symbol) not in orig_syms for p in edit.pins) and has_gone_pin(
            workspace, orig_pins, file_cache
        ):
            return [_fi("diff-required", edit.code, op_kind="env", is_env=True)]
    return []


def _check_proposal_pins(
    workspace: FactsWorkspace,
    register: FactsRegister,
    prop: StagedFactProposal,
    parsed_diff: ParsedDiff | None,
    live_sigs: Mapping[PinSigKey, str],
    is_export: bool,
    file_cache: dict[tuple[str, str], SourceFileRead],
) -> tuple[list[FactIssue], list[Pin]]:
    quote_bad = not_new_bad = False
    dup_code: str | None = None
    recomputed: list[Pin] = []
    for pin in prop.pins:
        new_pin, sliced = recompute_pin(workspace, register, pin, is_export, file_cache)
        if new_pin is None or sliced is None:
            quote_bad = True
            continue
        recomputed.append(new_pin)
        if parsed_diff is not None and not quote_lies_on_added_line(sliced, pin.quote, parsed_diff):
            not_new_bad = True
        sig = PinSigKey(repo=normalize_repo_key(pin.repo), path=pin.path, symbol=pin.symbol, quote=pin.quote)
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
    live_sigs: dict[PinSigKey, str],
    is_export: bool,
    file_cache: dict[tuple[str, str], SourceFileRead],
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
        live_sigs.setdefault(
            PinSigKey(repo=normalize_repo_key(pin.repo), path=pin.path, symbol=pin.symbol, quote=pin.quote), prop.code
        )
    return [], tuple(recomputed)


def _check_edit_pins(
    workspace: FactsWorkspace,
    register: FactsRegister,
    edit: StagedFactEdit,
    orig_syms: set[tuple[str, str, str]],
    has_gone: bool,
    parsed_diff: ParsedDiff | None,
    is_export: bool,
    file_cache: dict[tuple[str, str], SourceFileRead],
) -> tuple[list[FactIssue], list[Pin]]:
    quote_bad = not_new_bad = False
    recomputed: list[Pin] = []
    for pin in edit.pins:
        new_pin, sliced = recompute_pin(workspace, register, pin, is_export, file_cache)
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
    file_cache: dict[tuple[str, str], SourceFileRead],
) -> _EditValidation:
    live: Fact | None = register.facts.get(edit.code)
    if live is None:
        return _EditValidation(
            issues=[_fi("unknown-fact", edit.code, op_kind="edit")], pins=None, is_not_invalidated=False
        )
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
    has_gone = has_gone_pin(workspace, orig_pins, file_cache)
    if any((normalize_repo_key(p.repo), p.path, p.symbol) not in orig_syms for p in edit.pins) and not has_gone:
        issues.append(_fi("moves-fact", edit.code, op_kind="edit"))
    if not edit.pins:
        return _EditValidation(
            issues=[*issues, _fi("quote-in-symbol", edit.code, op_kind="edit")],
            pins=None,
            is_not_invalidated=is_not_inv,
        )
    pin_issues, recomputed = _check_edit_pins(
        workspace, register, edit, orig_syms, has_gone, parsed_diff, is_export, file_cache
    )
    issues.extend(pin_issues)
    return _EditValidation(issues=issues, pins=None if issues else tuple(recomputed), is_not_invalidated=is_not_inv)


def _is_valid_replacement(
    register: FactsRegister,
    code: str,
    replaced_by: str,
    valid_proposed: Collection[str],
    run_id: str,
    is_export: bool,
) -> bool:
    if replaced_by == code:
        return False
    if replaced_by in valid_proposed:
        return True
    live = register.facts.get(replaced_by)
    if live is None or live.state == FactState.RETIRED:
        return False
    return not (is_export and live.state == FactState.PROPOSED and live.run_id == run_id)


def _validate_retirement(
    workspace: FactsWorkspace,
    register: FactsRegister,
    ret: StagedFactRetirement,
    valid_proposed: Collection[str],
    run_id: str,
    is_export: bool,
    file_cache: dict[tuple[str, str], SourceFileRead],
) -> list[FactIssue]:
    issues = [_fi("reason-required", ret.code, op_kind="retire")] if not ret.reason.strip() else []
    pins = _orig_pins_for_retire(register, ret, run_id, is_export)
    if pins is None:
        return [*issues, _fi("unknown-fact", ret.code, op_kind="retire")]
    if ret.replaced_by is not None and not _is_valid_replacement(
        register, ret.code, ret.replaced_by, valid_proposed, run_id, is_export
    ):
        issues.append(
            _fi(
                "unknown-fact",
                ret.code,
                detail=f"{ret.code} replaced_by unknown fact {ret.replaced_by}",
                op_kind="retire",
            )
        )
    for pin in pins:
        chk = slice_pin_source(workspace, pin, file_cache)
        if chk.error is not None:
            issues.append(
                _fi(
                    "still-supported",
                    ret.code,
                    detail=f"{ret.code}: cannot verify pin ({chk.error})",
                    op_kind="retire",
                )
            )
            break
        if chk.sliced is not None and pin.quote in chk.sliced.text:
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
    file_cache: dict[tuple[str, str], SourceFileRead],
) -> _AllEditsValidation:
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
        res = _validate_edit(workspace, register, edit, parsed_diff, staged.run_id, is_export, file_cache)
        if res.issues:
            issues.extend(res.issues)
            invalid.add(edit.code)
            recomp.append(None)
            if res.is_not_invalidated:
                not_inv.add(edit.code)
        else:
            recomp.append(res.pins)
    return _AllEditsValidation(
        issues=issues,
        recomputed_pins=tuple(recomp),
        invalid_codes=invalid,
        not_invalidated_codes=not_inv,
        seen_codes=seen_codes,
    )


def _validate_all_retirements(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    valid_proposed: Collection[str],
    seen_edit_codes: Collection[str],
    is_export: bool,
    file_cache: dict[tuple[str, str], SourceFileRead],
) -> tuple[list[FactIssue], set[str]]:
    issues: list[FactIssue] = []
    invalid_rets: set[str] = set()
    seen_ret_codes: set[str] = set()
    for ret in staged.retired:
        if ret.code in seen_ret_codes:
            issues.append(_fi("duplicate", ret.code, detail=f"duplicate retirement for {ret.code}", op_kind="retire"))
            continue
        seen_ret_codes.add(ret.code)
        if ret.code in seen_edit_codes:
            issues.append(_fi("duplicate", ret.code, detail=f"{ret.code} is both edited and retired", op_kind="retire"))
            invalid_rets.add(ret.code)
        if r_issues := _validate_retirement(
            workspace, register, ret, valid_proposed, staged.run_id, is_export, file_cache
        ):
            issues.extend(r_issues)
            invalid_rets.add(ret.code)
    return issues, invalid_rets


def _load_diff_if_given(diff_path: Path | None) -> ParsedDiff | None:
    if diff_path is None:
        return None
    if not diff_path.is_file():
        raise FactsValidationError(f"Diff file not found: {diff_path}")
    return parse_unified_diff(read_text_bounded(diff_path, limits.MAX_DIFF_FILE_BYTES, label="diff file"))


def validate_fact_operations(
    workspace: FactsWorkspace,
    register: FactsRegister,
    staged: StagedFactsChange,
    *,
    is_export: bool,
    diff_path: Path | None,
) -> FactValidationReport:
    parsed_diff = _load_diff_if_given(diff_path)
    file_cache: dict[tuple[str, str], SourceFileRead] = {}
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
    valid_props: set[str] = set()
    live_sigs = _build_live_pin_sigs(register, staged.run_id, is_export)
    for prop in staged.proposed:
        p_issues, p_pins = _validate_proposal(workspace, register, prop, parsed_diff, live_sigs, is_export, file_cache)
        if p_issues:
            op_issues.extend(p_issues)
            invalid_props.add(prop.code)
            recomp_props.append(None)
        else:
            valid_props.add(prop.code)
            recomp_props.append(p_pins)

    edits_res = _validate_all_edits(workspace, register, staged, parsed_diff, is_export, file_cache)
    op_issues.extend(edits_res.issues)
    ret_issues, invalid_rets = _validate_all_retirements(
        workspace, register, staged, valid_props, edits_res.seen_codes, is_export, file_cache
    )
    op_issues.extend(ret_issues)

    handled = {e.code for e in staged.updating if e.code not in edits_res.invalid_codes} | {
        r.code for r in staged.retired if r.code not in invalid_rets
    }
    op_issues.extend(_find_unhandled_facts(register, parsed_diff, handled))
    return FactValidationReport(
        env_issues=(),
        op_issues=tuple(op_issues),
        recomputed_proposal_pins=tuple(recomp_props),
        recomputed_edit_pins=edits_res.recomputed_pins,
        invalid_proposals=frozenset(invalid_props),
        invalid_edits=frozenset(edits_res.invalid_codes),
        not_invalidated_edits=frozenset(edits_res.not_invalidated_codes),
        invalid_retirements=frozenset(invalid_rets),
        parsed_diff=parsed_diff,
    )
