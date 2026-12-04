"""Serialization helpers for `*.codes.yml` tombstones, settled runs, and recorded exceptions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from .schema import CODE_RE, FactsRegister, RecordedException, RetiredTombstone, SettledRunRecord, SettleOutcome


def _parse_retired_entry(entry: dict[str, object]) -> RetiredTombstone:
    code, surf_raw = str(entry["code"]), entry.get("surface")
    match = CODE_RE.match(code)
    surf = surf_raw.lower() if isinstance(surf_raw, str) and surf_raw else (match.group(2).lower() if match else "api")
    to_raw, rb, run_id = entry.get("to"), entry.get("replacedBy"), entry.get("runId")
    first_to = to_raw[0] if isinstance(to_raw, list) and to_raw and isinstance(to_raw[0], str) else ""
    repl = str(first_to) if first_to else (str(rb) if isinstance(rb, str) and rb else None)
    return RetiredTombstone(
        code=code,
        surface=surf,
        kind=str(entry.get("kind") or "fact"),
        summary=str(entry.get("title") or entry.get("summary") or ""),
        reason=str(entry.get("reason") or ""),
        retired_at=str(entry.get("date") or entry.get("retiredAt") or ""),
        replaced_by=repl,
        run_id=str(run_id) if isinstance(run_id, str) and run_id else None,
        leaf_key=str(entry.get("key") or code),
        op=str(entry.get("op") or "retire"),
    )


def _load_retired_map(codes_data: Mapping[str, object]) -> dict[str, RetiredTombstone]:
    raw = codes_data.get("retiredLeaves")
    return (
        {str(e["code"]): _parse_retired_entry(e) for e in raw if isinstance(e, dict) and e.get("code")}
        if isinstance(raw, list)
        else {}
    )


def _load_settled_runs(codes_data: Mapping[str, object]) -> dict[str, SettledRunRecord]:
    raw = codes_data.get("settledRuns")
    if not isinstance(raw, dict):
        return {}
    settled: dict[str, SettledRunRecord] = {}
    for rk, entry in raw.items():
        if isinstance(entry, dict) and str(rk):
            try:
                settled[str(rk)] = SettledRunRecord(
                    run_id=str(rk),
                    pr=int(entry["pr"]),
                    outcome=SettleOutcome(str(entry.get("outcome") or "merged")),
                    settled_at=str(entry.get("settledAt") or ""),
                )
            except (KeyError, TypeError, ValueError):
                pass
    return settled


def load_recorded_exceptions(codes_data: Mapping[str, object]) -> tuple[RecordedException, ...]:
    raw = codes_data.get("exceptions")
    if not isinstance(raw, list):
        return ()
    return tuple(
        RecordedException(
            run_id=str(e.get("runId") or ""),
            pr=p if isinstance((p := e.get("pr")), int) and not isinstance(p, bool) else 0,
            rule=str(e.get("rule") or ""),
            target=str(e.get("target") or ""),
            why=str(e.get("why") or ""),
            date=str(e.get("date") or ""),
        )
        for e in raw
        if isinstance(e, dict)
    )


def append_recorded_exceptions(register: FactsRegister, exceptions: Sequence[RecordedException]) -> None:
    if not exceptions:
        return
    raw = register.codes_meta.get("exceptions")
    items: list[dict[str, object]] = [dict(e) for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []
    items.extend(
        {"runId": e.run_id, "pr": e.pr, "rule": e.rule, "target": e.target, "why": e.why, "date": e.date}
        for e in exceptions
    )
    register.codes_meta["exceptions"] = items


def _serialize_retired_tombstones(retired: Mapping[str, RetiredTombstone]) -> list[dict[str, object]]:
    return [
        {
            "code": t.code,
            "key": t.leaf_key or t.code,
            "title": t.summary,
            "op": t.op or "retire",
            "to": [t.replaced_by] if t.replaced_by is not None else [],
            "date": t.retired_at,
            "reason": t.reason,
            "surface": t.surface,
            "kind": t.kind,
            **({"runId": t.run_id} if t.run_id is not None else {}),
        }
        for code in sorted(retired)
        if (t := retired[code])
    ]
