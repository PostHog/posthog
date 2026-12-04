"""Bounded `--stdin` decoding and command input builders for `facts`."""

from __future__ import annotations

import sys
import json
import argparse
from collections.abc import Sequence

from . import limits
from .rules import format_refusal
from .schema import (
    BindDraftInput,
    BindInput,
    EditDraftInput,
    EditInput,
    FactPort,
    FactsUsageError,
    FactsValidationError,
    GroomInput,
    GroomVerdictInput,
    PinSpec,
    ProposeDraftInput,
    ProposeInput,
    VerdictKind,
)
from .validate_facts import parse_port_flag, validate_port_spec


def _parse_pin_flag(pin_str: str, quote_str: str) -> PinSpec:
    if ":" not in pin_str or "#" not in pin_str:
        raise FactsUsageError(f"Invalid --pin format {pin_str!r}; expected <repo>:<path>#<symbol>.")
    repo, rest = pin_str.split(":", 1)
    path, symbol = rest.rsplit("#", 1)
    if not repo.strip() or not path.strip() or not symbol.strip():
        raise FactsUsageError(f"Invalid --pin format {pin_str!r}; expected <repo>:<path>#<symbol>.")
    return PinSpec(repo=repo.strip(), path=path.strip(), symbol=symbol.strip(), quote=quote_str)


def _pair_pin_quote_flags(pins: Sequence[str], quotes: Sequence[str]) -> tuple[PinSpec, ...]:
    if len(pins) != len(quotes):
        raise FactsUsageError("Each --pin must be paired with a matching --quote.")
    return tuple(_parse_pin_flag(p, q) for p, q in zip(pins, quotes, strict=True))


def _load_stdin_list(stdin_text: str | None, key: str, command_label: str) -> list[object]:
    if stdin_text is not None:
        if len(stdin_text.encode("utf-8")) > limits.MAX_STDIN_BYTES:
            raise FactsUsageError(f"{command_label} stdin payload exceeds {limits.MAX_STDIN_BYTES} bytes.")
        raw_text = stdin_text
    else:
        try:
            raw_bytes = sys.stdin.buffer.read(limits.MAX_STDIN_BYTES + 1)
            if len(raw_bytes) > limits.MAX_STDIN_BYTES:
                raise FactsUsageError(f"{command_label} stdin payload exceeds {limits.MAX_STDIN_BYTES} bytes.")
            raw_text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as err:
            raise FactsUsageError(f"{command_label} failed reading UTF-8 stdin: {err}") from err
    try:
        parsed = json.loads(raw_text)
    except ValueError as err:
        raise FactsUsageError(f"{command_label} invalid JSON on stdin: {err}") from err
    if not isinstance(parsed, dict) or not isinstance(items := parsed.get(key), list) or not items:
        raise FactsUsageError(f"{command_label} stdin JSON must contain a non-empty {key!r} list.")
    if len(items) > limits.MAX_STDIN_BATCH_ITEMS:
        raise FactsUsageError(f"{command_label} stdin batch exceeds {limits.MAX_STDIN_BATCH_ITEMS} items.")
    return items


def _parse_stdin_pins(raw_pins: object) -> tuple[PinSpec, ...]:
    if not isinstance(raw_pins, list):
        raise FactsUsageError("Batch 'pins' must be a JSON list.")
    specs: list[PinSpec] = []
    for item in raw_pins:
        if not isinstance(item, dict):
            raise FactsUsageError("Each pin entry must be a JSON object.")
        repo, path, symbol, quote = item.get("repo"), item.get("path"), item.get("symbol"), item.get("quote")
        if (
            not isinstance(repo, str)
            or not repo.strip()
            or not isinstance(path, str)
            or not path.strip()
            or not isinstance(symbol, str)
            or not symbol.strip()
            or not isinstance(quote, str)
        ):
            raise FactsUsageError("Each pin entry requires string 'repo', 'path', 'symbol', and 'quote'.")
        specs.append(PinSpec(repo=repo.strip(), path=path.strip(), symbol=symbol.strip(), quote=quote))
    return tuple(specs)


def _parse_stdin_ports(raw_ports: object) -> tuple[FactPort, ...]:
    if not isinstance(raw_ports, list):
        raise FactsValidationError(format_refusal("port-format", str(raw_ports)))
    out: list[FactPort] = []
    for item in raw_ports:
        if isinstance(item, str):
            out.append(parse_port_flag(item))
            continue
        if not isinstance(item, dict):
            raise FactsValidationError(format_refusal("port-format", str(item)))
        kind = str(item.get("kind") or "")
        direction = str(item.get("direction") or "")
        key = str(item.get("key") or "")
        port = FactPort(kind=kind, direction=direction, key=key)
        if not validate_port_spec(port):
            raise FactsValidationError(format_refusal("port-format", f"{kind}:{direction}:{key}"))
        out.append(port)
    return tuple(out)


def _build_groom_input(product: str, args: argparse.Namespace, stdin_text: str | None) -> GroomInput:
    if args.stdin:
        verdicts: list[GroomVerdictInput] = []
        for item in _load_stdin_list(stdin_text, "verdicts", "groom"):
            if not isinstance(item, dict):
                raise FactsUsageError("Each groom verdict must be a JSON object.")
            cid = item.get("claimId", item.get("claim_id"))
            raw_v = item.get("verdict")
            reason = item.get("reason")
            if not isinstance(cid, str) or not cid or not isinstance(raw_v, str) or not isinstance(reason, str):
                raise FactsUsageError("Each groom verdict requires 'claimId', 'verdict', and 'reason'.")
            try:
                verdict = VerdictKind(raw_v)
            except ValueError as err:
                raise FactsUsageError(f"Unknown verdict {raw_v!r}.") from err
            verdicts.append(GroomVerdictInput(claim_id=cid, verdict=verdict, reason=reason))
        return GroomInput(product=product, verdicts=tuple(verdicts), batch=True)

    if not args.claim_id or not (args.clear or args.contradicted) or args.reason is None:
        raise FactsUsageError("groom requires <claim_id>, --clear/--contradicted, and --reason (or --stdin).")
    verdict = VerdictKind.CLEAR if args.clear else VerdictKind.CONTRADICTED
    return GroomInput(
        product=product,
        verdicts=(GroomVerdictInput(claim_id=args.claim_id, verdict=verdict, reason=args.reason),),
        batch=False,
    )


def _build_propose_input(product: str, run_id: str, args: argparse.Namespace, stdin_text: str | None) -> ProposeInput:
    if args.stdin:
        drafts: list[ProposeDraftInput] = []
        for item in _load_stdin_list(stdin_text, "facts", "propose"):
            if not isinstance(item, dict):
                raise FactsUsageError("Each propose entry must be a JSON object.")
            surface, summary = item.get("surface"), item.get("summary")
            if (
                not isinstance(surface, str)
                or not surface.strip()
                or not isinstance(summary, str)
                or not summary.strip()
            ):
                raise FactsUsageError("Each propose entry requires non-empty 'surface' and 'summary'.")
            pins = _parse_stdin_pins(item.get("pins"))
            if not pins:
                raise FactsUsageError("Each propose entry requires at least one pin.")
            ports = _parse_stdin_ports(item["ports"]) if item.get("ports") is not None else ()
            flag = item.get("flag")
            drafts.append(
                ProposeDraftInput(
                    surface=surface.strip(),
                    summary=summary.strip(),
                    pins=pins,
                    flag=str(flag) if isinstance(flag, str) and flag else None,
                    ports=ports,
                )
            )
        return ProposeInput(product=product, run_id=run_id, facts=tuple(drafts), batch=True, diff_path=args.diff)

    if not args.surface or not args.summary or not args.pins:
        raise FactsUsageError("propose requires --surface, --summary, and --pin/--quote (or --stdin).")
    pins = _pair_pin_quote_flags(args.pins, args.quotes)
    ports = tuple(parse_port_flag(raw) for raw in args.ports)
    return ProposeInput(
        product=product,
        run_id=run_id,
        facts=(ProposeDraftInput(surface=args.surface, summary=args.summary, pins=pins, flag=args.flag, ports=ports),),
        batch=False,
        diff_path=args.diff,
    )


def _build_edit_input(product: str, run_id: str, args: argparse.Namespace, stdin_text: str | None) -> EditInput:
    if args.stdin:
        drafts: list[EditDraftInput] = []
        for item in _load_stdin_list(stdin_text, "edits", "edit"):
            if not isinstance(item, dict):
                raise FactsUsageError("Each edit entry must be a JSON object.")
            code = item.get("code")
            if not isinstance(code, str) or not code.strip():
                raise FactsUsageError("Each edit entry requires 'code'.")
            summary = item.get("summary")
            pins = _parse_stdin_pins(item["pins"]) if item.get("pins") is not None else ()
            ports = _parse_stdin_ports(item["ports"]) if item.get("ports") is not None else None
            drafts.append(
                EditDraftInput(
                    code=code.strip(),
                    summary=summary if isinstance(summary, str) else None,
                    pins=pins,
                    ports=ports,
                )
            )
        return EditInput(product=product, run_id=run_id, edits=tuple(drafts), batch=True, diff_path=args.diff)

    if not args.code:
        raise FactsUsageError("edit requires <code> (or --stdin).")
    pins = _pair_pin_quote_flags(args.pins, args.quotes)
    if args.summary is None and not pins and args.ports is None:
        raise FactsUsageError("edit requires at least one of --summary, --pin/--quote, or --port.")
    ports = tuple(parse_port_flag(raw) for raw in args.ports) if args.ports is not None else None
    return EditInput(
        product=product,
        run_id=run_id,
        edits=(EditDraftInput(code=args.code, summary=args.summary, pins=pins, ports=ports),),
        batch=False,
        diff_path=args.diff,
    )


def _validate_bind_draft(draft: BindDraftInput) -> BindDraftInput:
    if draft.why is None:
        raise FactsUsageError("bind requires --why (or 'why' in --stdin entry).")
    if draft.removed:
        if not draft.claim_id or draft.codes or draft.prose or draft.structural or draft.line is not None:
            raise FactsUsageError("bind --removed requires --claim and forbids --codes, --prose, --structural, --line.")
        return draft
    if draft.line is None and not draft.claim_id:
        raise FactsUsageError("bind requires --line and/or --claim.")
    if draft.structural and (draft.codes or draft.prose):
        raise FactsUsageError("bind --structural cannot be combined with --codes or --prose.")
    if not draft.codes and not draft.prose and not draft.structural:
        raise FactsUsageError("bind requires --codes, --prose, --structural, or --removed.")
    return draft


def _parse_stdin_bind_entry(item: object) -> BindDraftInput:
    if not isinstance(item, dict):
        raise FactsUsageError("Each bind entry must be a JSON object.")
    raw_line = item.get("line")
    if raw_line is not None and (not isinstance(raw_line, int) or isinstance(raw_line, bool)):
        raise FactsUsageError("bind entry 'line' must be an integer.")
    raw_cid = item.get("claimId", item.get("claim_id"))
    raw_codes = item.get("codes")
    if raw_codes is not None and not isinstance(raw_codes, list):
        raise FactsUsageError("bind entry 'codes' must be a JSON list.")
    codes = tuple(str(c).strip() for c in raw_codes if str(c).strip()) if isinstance(raw_codes, list) else ()
    raw_prose = item.get("prose", item.get("proseRef"))
    raw_why = item.get("why")
    if raw_why is not None and not isinstance(raw_why, str):
        raise FactsUsageError("bind entry 'why' must be a string.")
    raw_rule = item.get("rule")
    return _validate_bind_draft(
        BindDraftInput(
            line=raw_line,
            claim_id=str(raw_cid) if isinstance(raw_cid, str) and raw_cid else None,
            codes=codes,
            prose=str(raw_prose) if isinstance(raw_prose, str) and raw_prose else None,
            why=raw_why,
            structural=bool(item.get("structural", False)),
            rule=str(raw_rule) if isinstance(raw_rule, str) and raw_rule else None,
            removed=bool(item.get("removed", False)),
        )
    )


def _build_bind_input(product: str, run_id: str | None, args: argparse.Namespace, stdin_text: str | None) -> BindInput:
    if args.stdin:
        drafts = tuple(_parse_stdin_bind_entry(item) for item in _load_stdin_list(stdin_text, "bindings", "bind"))
        return BindInput(product=product, page=args.page, bindings=drafts, run_id=run_id, batch=True)
    codes = tuple(c.strip() for c in args.codes.split(",") if c.strip()) if args.codes else ()
    draft = _validate_bind_draft(
        BindDraftInput(
            line=args.line,
            claim_id=args.claim_id,
            codes=codes,
            prose=args.prose,
            why=args.why,
            structural=bool(args.structural),
            rule=args.rule,
            removed=bool(args.removed),
        )
    )
    return BindInput(product=product, page=args.page, bindings=(draft,), run_id=run_id, batch=False)
