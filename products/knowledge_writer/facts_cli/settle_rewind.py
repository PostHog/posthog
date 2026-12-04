"""Same-run sandbox overlay rewind helpers for `facts verify` and `facts settle`."""

from __future__ import annotations

from dataclasses import replace

from .schema import Fact, FactsRegister, FactState
from .staged import StagedFactsChange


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


def rewind_same_run_sandbox_overlay(register: FactsRegister, run_id: str) -> None:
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
