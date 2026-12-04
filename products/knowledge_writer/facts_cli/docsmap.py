"""Docsmap JSON and lazy outline section-reference loading/saving."""

from __future__ import annotations

import re
import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from . import limits
from .docsmap_sync import (
    CompletenessReport as CompletenessReport,
    _PieceLike as _PieceLike,
    _ranges_overlap,
    extract_claim_sections as extract_claim_sections,
    source_to_page_url as source_to_page_url,
    sync_merged_page_pieces as sync_merged_page_pieces,
    validate_register_completeness as validate_register_completeness,
)
from .git_io import load_json_bounded
from .outline import load_product_outline
from .schema import (
    BindBatchOutput as BindBatchOutput,
    BindDraftInput as BindDraftInput,
    BindInput as BindInput,
    BindOutput as BindOutput,
    Claim,
    ClaimState,
    FactsRegister,
    FactsValidationError,
)
from .shards import parse_lines_range
from .staged import atomic_write_text

_PIECE_SEQ_RE = re.compile(r"#p(\d+)$")


class LoadedDocsmapClaims(NamedTuple):
    claims: dict[str, Claim]
    aliases: dict[str, str]
    raw_docsmap: dict[str, object]
    outline_refs: dict[str, str]


class NormalizedBindPage(NamedTuple):
    source_path: str
    page_url: str


class PieceLineKey(NamedTuple):
    start_line: int
    end_line: int


def page_url_to_source(page_url: str) -> str:
    return page_url if page_url.startswith("contents/") else f"contents/{page_url.strip('/')}.mdx"


def load_outline_ref_map(facts_root: Path, product: str) -> dict[str, str]:
    return dict(load_product_outline(facts_root, product).section_refs)


def _docsmap_has_section_refs(pages: list[object]) -> bool:
    for page_obj in pages:
        pieces = page_obj.get("pieces") if isinstance(page_obj, dict) else None
        if not isinstance(pieces, list):
            continue
        for piece in pieces:
            facts = piece.get("facts") if isinstance(piece, dict) else None
            if isinstance(facts, list) and any("#" in str(item) for item in facts):
                return True
    return False


def resolve_piece_fact_codes(facts_raw: object, outline_refs: Mapping[str, str]) -> tuple[str, ...]:
    if not isinstance(facts_raw, list):
        return ()
    resolved: list[str] = []
    seen: set[str] = set()
    for item in facts_raw:
        code = outline_refs.get(str(item), str(item))
        if code and code not in seen:
            seen.add(code)
            resolved.append(code)
    return tuple(resolved)


def _opt_nonempty(value: object) -> str | None:
    return str(value) if isinstance(value, str) and value else None


def _parse_claim_state(raw: str | None, *, default: ClaimState | None, claim_id: str) -> ClaimState | None:
    if not raw:
        return default
    try:
        return ClaimState(raw)
    except ValueError as err:
        raise FactsValidationError(f"Invalid claim state {raw!r} on {claim_id}.") from err


def _claim_from_piece(
    piece: dict[str, object], *, source_path: str, page_url: str, outline_refs: Mapping[str, str]
) -> Claim | None:
    ccodes = piece.get("claimCodes")
    if not (isinstance(ccodes, list) and ccodes and isinstance(ccodes[0], str) and ccodes[0]):
        return None
    cid = str(ccodes[0])
    start_line, end_line = parse_lines_range(piece.get("lines"))
    line_num = start_line if start_line is not None else 1
    cross_raw, prev_raw, reason_raw = (
        piece.get("crossFacts"),
        _opt_nonempty(piece.get("prevState")),
        piece.get("reason"),
    )
    parsed_state = _parse_claim_state(str(piece.get("state") or "fresh"), default=ClaimState.FRESH, claim_id=cid)
    assert parsed_state is not None
    return Claim(
        claim_id=cid,
        page=source_path,
        line=line_num,
        end_line=end_line if end_line is not None else line_num,
        state=parsed_state,
        text=str(piece.get("text") or ""),
        codes=resolve_piece_fact_codes(piece.get("facts"), outline_refs),
        cross_codes=tuple(str(c) for c in cross_raw) if isinstance(cross_raw, list) else (),
        prose_ref=_opt_nonempty(piece.get("proseRef")),
        pending_run_id=_opt_nonempty(piece.get("pendingRunId")),
        prev_state=_parse_claim_state(prev_raw, default=None, claim_id=cid),
        heading_path=str(piece.get("headingPath") or ""),
        reason=str(reason_raw) if isinstance(reason_raw, str) else None,
        page_url=page_url,
        piece_id=str(piece.get("id") or ""),
        why=_opt_nonempty(piece.get("why")),
        rule=_opt_nonempty(piece.get("rule")),
        exception=_opt_nonempty(piece.get("exception")),
    )


def _load_page_claims(
    page_obj: Mapping[str, object], outline_refs: Mapping[str, str], claims: dict[str, Claim], aliases: dict[str, str]
) -> None:
    page_url = str(page_obj.get("page") or "")
    source_path = str(page_obj.get("source") or page_url_to_source(page_url))
    pieces = page_obj.get("pieces")
    if not isinstance(pieces, list):
        return
    for piece in pieces:
        if not isinstance(piece, dict):
            continue
        claim = _claim_from_piece(piece, source_path=source_path, page_url=page_url, outline_refs=outline_refs)
        if claim is None:
            continue
        claims[claim.claim_id] = claim
        aliases[claim.claim_id] = claim.claim_id
        if claim.piece_id:
            aliases[claim.piece_id] = claim.claim_id


def load_claims_from_docsmap(
    facts_root: Path, product: str, docsmap_path: Path, *, outline_refs: Mapping[str, str] | None = None
) -> LoadedDocsmapClaims:
    if not docsmap_path.is_file():
        return LoadedDocsmapClaims(claims={}, aliases={}, raw_docsmap={}, outline_refs={})
    raw_map = load_json_bounded(docsmap_path, limits.MAX_DOCSMAP_BYTES, label=f"docsmap {docsmap_path.name}")
    if not isinstance(raw_map, dict):
        return LoadedDocsmapClaims(claims={}, aliases={}, raw_docsmap={}, outline_refs={})
    pages = raw_map.get("pages")
    if not isinstance(pages, list):
        return LoadedDocsmapClaims(claims={}, aliases={}, raw_docsmap=raw_map, outline_refs={})
    claims: dict[str, Claim] = {}
    aliases: dict[str, str] = {}
    resolved_refs = (
        dict(outline_refs)
        if outline_refs is not None
        else (load_outline_ref_map(facts_root, product) if _docsmap_has_section_refs(pages) else {})
    )
    for page_obj in pages:
        if isinstance(page_obj, dict):
            _load_page_claims(page_obj, resolved_refs, claims, aliases)
    return LoadedDocsmapClaims(claims=claims, aliases=aliases, raw_docsmap=raw_map, outline_refs=resolved_refs)


def resolve_claim_id(register: FactsRegister, claim_id_or_piece_id: str) -> str | None:
    if claim_id_or_piece_id in register.claims:
        return claim_id_or_piece_id
    mapped = register.claim_aliases.get(claim_id_or_piece_id)
    return mapped if mapped is not None and mapped in register.claims else None


def _serialize_claim_facts(
    claim: Claim, base_piece: Mapping[str, object] | None, outline_refs: Mapping[str, str]
) -> list[str]:
    raw_facts = base_piece.get("facts") if base_piece is not None else None
    if not isinstance(raw_facts, list):
        return list(claim.codes)
    orig_list = [str(x) for x in raw_facts]
    if resolve_piece_fact_codes(orig_list, outline_refs) == claim.codes:
        return orig_list
    kept = set(claim.codes)
    out = [raw for raw in orig_list if outline_refs.get(raw, raw) in kept]
    covered = {outline_refs.get(raw, raw) for raw in out}
    for code in claim.codes:
        if code not in covered:
            covered.add(code)
            out.append(code)
    return out


def _next_piece_seq(pieces: Sequence[object], claims: Sequence[Claim] = ()) -> int:
    max_seq = -1
    for pc in pieces:
        pid = pc.get("id") if isinstance(pc, Mapping) else None
        if isinstance(pid, str) and (m := _PIECE_SEQ_RE.search(pid)) is not None:
            max_seq = max(max_seq, int(m.group(1)))
    for cl in claims:
        if cl.piece_id and (m := _PIECE_SEQ_RE.search(cl.piece_id)) is not None:
            max_seq = max(max_seq, int(m.group(1)))
    return max_seq + 1


def _resolve_piece_identity(
    claim: Claim, base_piece: Mapping[str, object] | None, piece_seq: int
) -> tuple[str, list[str]]:
    slug_stem = claim.page.removeprefix("contents/docs/").removesuffix(".mdx").removesuffix(".md")
    piece_id = (
        str(base_piece["id"])
        if base_piece is not None and base_piece.get("id")
        else (claim.piece_id or f"{slug_stem}#p{piece_seq}")
    )
    ccodes_raw = base_piece.get("claimCodes") if base_piece is not None else None
    if isinstance(ccodes_raw, list) and ccodes_raw:
        return piece_id, [str(c) for c in ccodes_raw]
    if claim.state == ClaimState.STRUCTURAL and claim.exception is None:
        return piece_id, []
    return (piece_id, [claim.claim_id]) if claim.claim_id and claim.claim_id != piece_id else (piece_id, [])


def _build_piece_dict(
    claim: Claim, base_piece: Mapping[str, object] | None, piece_seq: int, outline_refs: Mapping[str, str]
) -> dict[str, object]:
    piece_id, claim_codes = _resolve_piece_identity(claim, base_piece, piece_seq)
    end_ln = claim.end_line if claim.end_line is not None else claim.line
    prev_out = str(base_piece.get("outcome") or claim.state.value) if base_piece is not None else claim.state.value
    outcome_val = (
        prev_out
        if (base_piece is not None and str(base_piece.get("state") or "") == claim.state.value)
        else claim.state.value
    )
    raw_sections = base_piece.get("sections") if base_piece is not None else None
    sections = list(raw_sections) if isinstance(raw_sections, list) else []
    why_val = (
        claim.why
        if claim.why is not None
        else (claim.reason if claim.reason is not None else (str(base_piece.get("why") or "") if base_piece else ""))
    )
    out: dict[str, object] = {
        "id": piece_id,
        "claimCodes": claim_codes,
        "sections": sections,
        "kind": str(base_piece.get("kind") or "paragraph") if base_piece is not None else "paragraph",
        "lines": [claim.line, end_ln],
        "text": claim.text,
        "state": claim.state.value,
        "outcome": outcome_val,
        "verdict": base_piece.get("verdict") if base_piece is not None else None,
        "facts": _serialize_claim_facts(claim, base_piece, outline_refs),
        "crossFacts": list(claim.cross_codes),
        "quote": base_piece.get("quote") if base_piece is not None else None,
        "why": why_val,
        "group": base_piece.get("group") if base_piece is not None else None,
        "headingPath": claim.heading_path,
    }
    for key, val in (
        ("proseRef", claim.prose_ref),
        ("pendingRunId", claim.pending_run_id),
        ("prevState", claim.prev_state.value if claim.prev_state is not None else None),
        ("reason", claim.reason),
        ("rule", claim.rule),
        ("exception", claim.exception),
    ):
        if val is not None:
            out[key] = val
    return out


def _recompute_docsmap_totals(pages: list[dict[str, object]]) -> dict[str, int]:
    totals = {
        "fresh": 0,
        "prose-backed": 0,
        "stale": 0,
        "contradicted": 0,
        "structural": 0,
        "unverified": 0,
        "unbound": 0,
    }
    for pg in pages:
        raw_pieces = pg.get("pieces")
        if pg.get("live") is False or not isinstance(raw_pieces, list):
            continue
        for pc in raw_pieces:
            if not isinstance(pc, dict):
                continue
            st = str(pc.get("state") or "fresh")
            key = "prose-backed" if st == "unbound" and str(pc.get("outcome") or "") == "sdk-specs-only" else st
            totals[key] = totals.get(key, 0) + 1
    return totals


def _piece_line_sort_key(piece: Mapping[str, object]) -> PieceLineKey:
    s, e = parse_lines_range(piece.get("lines"))
    return PieceLineKey(start_line=s or 0, end_line=e or s or 0)


def _rebuild_existing_page(
    page_obj: dict[str, object], remaining_claims: dict[str, Claim], outline_refs: Mapping[str, str]
) -> dict[str, object]:
    page_url = str(page_obj.get("page") or "")
    source_path = str(page_obj.get("source") or page_url_to_source(page_url))
    raw_pieces_val = page_obj.get("pieces")
    raw_pieces = raw_pieces_val if isinstance(raw_pieces_val, list) else []
    extras = sorted(
        (c for c in remaining_claims.values() if c.page in (source_path, page_url)), key=lambda c: (c.line, c.claim_id)
    )
    next_seq = _next_piece_seq(raw_pieces, extras)
    unclaimed_raw: list[dict[str, object]] = []
    claimed_out: list[dict[str, object]] = []
    claim_ranges: list[tuple[int, int]] = []
    for pc in raw_pieces:
        if not isinstance(pc, dict):
            continue
        ccodes = pc.get("claimCodes")
        if not (isinstance(ccodes, list) and ccodes and isinstance(ccodes[0], str) and ccodes[0]):
            unclaimed_raw.append(pc)
            continue
        orig_cid = str(ccodes[0])
        cl = remaining_claims.pop(orig_cid, None)
        if cl is not None and cl.page in (source_path, page_url):
            built = _build_piece_dict(cl, pc, next_seq, outline_refs)
            if not pc.get("id") and not cl.piece_id:
                next_seq += 1
            claimed_out.append(built)
            claim_ranges.append((cl.line, cl.end_line if cl.end_line is not None else cl.line))
        elif cl is not None:
            remaining_claims[orig_cid] = cl

    for extra in extras:
        if extra.claim_id not in remaining_claims:
            continue
        remaining_claims.pop(extra.claim_id, None)
        claimed_out.append(_build_piece_dict(extra, None, next_seq, outline_refs))
        if not extra.piece_id:
            next_seq += 1
        claim_ranges.append((extra.line, extra.end_line if extra.end_line is not None else extra.line))

    kept_unclaimed = [
        pc
        for pc in unclaimed_raw
        if not (
            (rng := parse_lines_range(pc.get("lines")))[0] is not None
            and _ranges_overlap(rng[0], rng[1] or rng[0], claim_ranges)
        )
    ]
    raw_groups = page_obj.get("groups")
    return {
        "page": page_url or source_to_page_url(source_path),
        "source": source_path,
        "live": bool(page_obj.get("live", True)),
        "groups": list(raw_groups) if isinstance(raw_groups, list) else [],
        "pieces": sorted([*kept_unclaimed, *claimed_out], key=_piece_line_sort_key),
    }


def _updated_docsmap_pins(raw_meta: Mapping[str, object], register: FactsRegister) -> dict[str, object]:
    raw_pins = raw_meta.get("pins")
    pins_dict: dict[str, object] = dict(raw_pins) if isinstance(raw_pins, dict) else {}
    had_initial_pins = bool(pins_dict)
    fact_repos = {pin.repo for fact in register.facts.values() for pin in fact.pins if pin.repo}
    for rk, sha in register.repos.items():
        if sha and (rk in pins_dict or rk in fact_repos or not had_initial_pins):
            pins_dict[rk] = sha
    return pins_dict


def save_docsmap_json(facts_root: Path, register: FactsRegister) -> None:
    if not register.claims_loaded:
        return
    docsmap_file = facts_root / "data" / f"{register.product}.docsmap.json"
    if not register.docsmap_meta and not docsmap_file.is_file() and not register.claims:
        return

    raw_meta = copy.deepcopy(register.docsmap_meta) if register.docsmap_meta else {}
    pins_dict = _updated_docsmap_pins(raw_meta, register)

    remaining_claims = dict(register.claims)
    raw_pages = raw_meta.get("pages")
    pages_out = (
        [
            _rebuild_existing_page(pg, remaining_claims, register.outline_refs)
            for pg in raw_pages
            if isinstance(pg, dict)
        ]
        if isinstance(raw_pages, list)
        else []
    )
    by_new_page: dict[str, list[Claim]] = {}
    for leftover in sorted(remaining_claims.values(), key=lambda c: (c.page, c.line, c.claim_id)):
        by_new_page.setdefault(leftover.page, []).append(leftover)
    for new_src, page_claims in sorted(by_new_page.items()):
        source_norm = page_url_to_source(new_src) if new_src.startswith("/docs/") else new_src
        url_norm = new_src if new_src.startswith("/docs/") else source_to_page_url(new_src)
        next_seq = _next_piece_seq((), page_claims)
        new_pieces: list[dict[str, object]] = []
        for cl in page_claims:
            new_pieces.append(_build_piece_dict(cl, None, next_seq, register.outline_refs))
            if not cl.piece_id:
                next_seq += 1
        pages_out.append(
            {
                "page": url_norm,
                "source": source_norm,
                "live": True,
                "groups": [],
                "pieces": new_pieces,
            }
        )

    raw_findings = raw_meta.get("findings")
    docsmap_out = {
        "tool": str(raw_meta.get("tool") or register.product),
        "pins": pins_dict,
        "totals": _recompute_docsmap_totals(pages_out),
        "pages": pages_out,
        "findings": list(raw_findings) if isinstance(raw_findings, list) else [],
    }
    atomic_write_text(docsmap_file, json.dumps(docsmap_out, indent=2, ensure_ascii=False) + "\n")


def normalize_bind_page(register: FactsRegister, raw_page: str) -> NormalizedBindPage:
    cleaned = raw_page.strip()
    for cl in register.claims.values():
        if cleaned in (cl.page, cl.page_url):
            return NormalizedBindPage(source_path=cl.page, page_url=cl.page_url)
    if cleaned.startswith("/docs/"):
        return NormalizedBindPage(source_path=f"contents/{cleaned.lstrip('/')}.mdx", page_url=cleaned)
    rel = cleaned.removeprefix("contents/").removesuffix(".mdx").removesuffix(".md").removesuffix("/index")
    return NormalizedBindPage(source_path=cleaned, page_url="/" + rel.lstrip("/"))
