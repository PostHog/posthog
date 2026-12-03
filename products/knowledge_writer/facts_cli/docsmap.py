"""Docsmap JSON and lazy outline section-reference loading/saving."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from . import limits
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


class _PieceLike(Protocol):
    kind: str
    heading_path: str
    start_line: int
    end_line: int
    text: str


@dataclass(frozen=True, kw_only=True, slots=True)
class CompletenessReport:
    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def source_to_page_url(source_or_url: str) -> str:
    cleaned = source_or_url.strip()
    if cleaned.startswith("/docs/"):
        return cleaned
    rel = cleaned.removeprefix("contents/")
    for suffix in ("/index.mdx", "/index.md", ".mdx", ".md"):
        if rel.endswith(suffix):
            rel = rel[: -len(suffix)]
            break
    return "/" + rel.lstrip("/")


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
) -> tuple[dict[str, Claim], dict[str, str], dict[str, object], dict[str, str]]:
    if not docsmap_path.is_file():
        return {}, {}, {}, {}
    raw_map = load_json_bounded(docsmap_path, limits.MAX_DOCSMAP_BYTES, label=f"docsmap {docsmap_path.name}")
    if not isinstance(raw_map, dict):
        return {}, {}, {}, {}
    pages = raw_map.get("pages")
    if not isinstance(pages, list):
        return {}, {}, raw_map, {}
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
    return claims, aliases, raw_map, resolved_refs


def resolve_claim_id(register: FactsRegister, claim_id_or_piece_id: str) -> str | None:
    if claim_id_or_piece_id in register.claims:
        return claim_id_or_piece_id
    mapped = register.claim_aliases.get(claim_id_or_piece_id)
    return mapped if mapped is not None and mapped in register.claims else None


def _serialize_claim_facts(
    claim: Claim, base_piece: Mapping[str, object] | None, outline_refs: Mapping[str, str]
) -> list[str]:
    if base_piece is None or not isinstance(base_piece.get("facts"), list):
        return list(claim.codes)
    orig_list = [str(x) for x in base_piece["facts"]]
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
    sections = list(base_piece["sections"]) if base_piece and isinstance(base_piece.get("sections"), list) else []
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
        if pg.get("live") is False or not isinstance(pg.get("pieces"), list):
            continue
        for pc in pg["pieces"]:
            if not isinstance(pc, dict):
                continue
            st = str(pc.get("state") or "fresh")
            key = "prose-backed" if st == "unbound" and str(pc.get("outcome") or "") == "sdk-specs-only" else st
            totals[key] = totals.get(key, 0) + 1
    return totals


def _piece_line_sort_key(piece: Mapping[str, object]) -> tuple[int, int]:
    s, e = parse_lines_range(piece.get("lines"))
    return (s or 0, e or s or 0)


def _ranges_overlap(start_a: int, end_a: int, ranges: Sequence[tuple[int, int]]) -> bool:
    return any(s <= end_a and start_a <= e for s, e in ranges)


def _rebuild_existing_page(
    page_obj: dict[str, object], remaining_claims: dict[str, Claim], outline_refs: Mapping[str, str]
) -> dict[str, object]:
    page_url = str(page_obj.get("page") or "")
    source_path = str(page_obj.get("source") or page_url_to_source(page_url))
    unclaimed_raw: list[dict[str, object]] = []
    claimed_out: list[dict[str, object]] = []
    claim_ranges: list[tuple[int, int]] = []
    for pc in page_obj["pieces"] if isinstance(page_obj.get("pieces"), list) else ():
        if not isinstance(pc, dict):
            continue
        ccodes = pc.get("claimCodes")
        if not (isinstance(ccodes, list) and ccodes and isinstance(ccodes[0], str) and ccodes[0]):
            unclaimed_raw.append(pc)
            continue
        orig_cid = str(ccodes[0])
        cl = remaining_claims.pop(orig_cid, None)
        if cl is not None and cl.page in (source_path, page_url):
            claimed_out.append(_build_piece_dict(cl, pc, len(claimed_out), outline_refs))
            claim_ranges.append((cl.line, cl.end_line if cl.end_line is not None else cl.line))
        elif cl is not None:
            remaining_claims[orig_cid] = cl

    extras = sorted(
        (c for c in remaining_claims.values() if c.page in (source_path, page_url)), key=lambda c: (c.line, c.claim_id)
    )
    for extra in extras:
        remaining_claims.pop(extra.claim_id, None)
        claimed_out.append(_build_piece_dict(extra, None, len(claimed_out), outline_refs))
        claim_ranges.append((extra.line, extra.end_line if extra.end_line is not None else extra.line))

    kept_unclaimed = [
        pc
        for pc in unclaimed_raw
        if not (
            (rng := parse_lines_range(pc.get("lines")))[0] is not None
            and _ranges_overlap(rng[0], rng[1] or rng[0], claim_ranges)
        )
    ]
    return {
        "page": page_url or source_to_page_url(source_path),
        "source": source_path,
        "live": bool(page_obj.get("live", True)),
        "groups": list(page_obj["groups"]) if isinstance(page_obj.get("groups"), list) else [],
        "pieces": sorted([*kept_unclaimed, *claimed_out], key=_piece_line_sort_key),
    }


def sync_merged_page_pieces(register: FactsRegister, page_source: str, merged_pieces: Sequence[_PieceLike]) -> None:
    pages_raw = register.docsmap_meta.get("pages")
    pages: list[dict[str, object]] = (
        [p for p in pages_raw if isinstance(p, dict)] if isinstance(pages_raw, list) else []
    )
    page_url = source_to_page_url(page_source)
    page_obj = next((p for p in pages if p.get("source") == page_source or p.get("page") == page_url), None)
    if page_obj is None:
        page_obj = {"page": page_url, "source": page_source, "live": True, "groups": [], "pieces": []}
        pages.append(page_obj)
    register.docsmap_meta["pages"] = pages

    raw_pieces = page_obj.get("pieces")
    pieces_list: list[dict[str, object]] = (
        [p for p in raw_pieces if isinstance(p, dict)] if isinstance(raw_pieces, list) else []
    )
    page_claims = [c for c in register.claims.values() if c.page in (page_source, page_url)]
    occupied: list[tuple[int, int]] = [(c.line, c.end_line if c.end_line is not None else c.line) for c in page_claims]
    for pc in pieces_list:
        if not (isinstance(pc.get("claimCodes"), list) and pc["claimCodes"]):
            s, e = parse_lines_range(pc.get("lines"))
            if s is not None:
                occupied.append((s, e if e is not None else s))

    claim_texts: dict[str, int] = {}
    for cl in page_claims:
        claim_texts[cl.text] = claim_texts.get(cl.text, 0) + 1
    seen_texts: dict[str, int] = {}
    slug_stem = page_source.removeprefix("contents/docs/").removesuffix(".mdx").removesuffix(".md")
    for mp in merged_pieces:
        if _ranges_overlap(mp.start_line, mp.end_line, occupied) or seen_texts.get(mp.text, 0) < claim_texts.get(
            mp.text, 0
        ):
            seen_texts[mp.text] = seen_texts.get(mp.text, 0) + 1
            continue
        st = "structural" if mp.kind in ("frontmatter", "import") else "unbound"
        pieces_list.append(
            {
                "id": f"{slug_stem}#line-{mp.start_line}",
                "claimCodes": [],
                "sections": [],
                "kind": mp.kind,
                "lines": [mp.start_line, mp.end_line],
                "text": mp.text,
                "state": st,
                "outcome": st,
                "verdict": None,
                "facts": [],
                "crossFacts": [],
                "quote": None,
                "why": "",
                "group": None,
                "headingPath": mp.heading_path,
            }
        )
        occupied.append((mp.start_line, mp.end_line))
    page_obj["pieces"] = pieces_list


def save_docsmap_json(facts_root: Path, register: FactsRegister) -> None:
    if not register.claims_loaded:
        return
    docsmap_file = facts_root / "data" / f"{register.product}.docsmap.json"
    if not register.docsmap_meta and not docsmap_file.is_file() and not register.claims:
        return

    raw_meta = copy.deepcopy(register.docsmap_meta) if register.docsmap_meta else {}
    pins_dict: dict[str, object] = dict(raw_meta["pins"]) if isinstance(raw_meta.get("pins"), dict) else {}
    had_initial_pins = bool(pins_dict)
    for rk, sha in register.repos.items():
        if rk in pins_dict or not had_initial_pins:
            pins_dict[rk] = sha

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
        pages_out.append(
            {
                "page": url_norm,
                "source": source_norm,
                "live": True,
                "groups": [],
                "pieces": [
                    _build_piece_dict(cl, None, idx, register.outline_refs) for idx, cl in enumerate(page_claims)
                ],
            }
        )

    docsmap_out = {
        "tool": str(raw_meta.get("tool") or register.product),
        "pins": pins_dict,
        "totals": _recompute_docsmap_totals(pages_out),
        "pages": pages_out,
        "findings": list(raw_meta["findings"]) if isinstance(raw_meta.get("findings"), list) else [],
    }
    atomic_write_text(docsmap_file, json.dumps(docsmap_out, indent=2, ensure_ascii=False) + "\n")


def normalize_bind_page(register: FactsRegister, raw_page: str) -> tuple[str, str]:
    cleaned = raw_page.strip()
    for cl in register.claims.values():
        if cleaned in (cl.page, cl.page_url):
            return cl.page, cl.page_url
    if cleaned.startswith("/docs/"):
        return f"contents/{cleaned.lstrip('/')}.mdx", cleaned
    rel = cleaned.removeprefix("contents/").removesuffix(".mdx").removesuffix(".md").removesuffix("/index")
    return cleaned, "/" + rel.lstrip("/")


def validate_register_completeness(register: FactsRegister, *, docs_dir: Path | None = None) -> CompletenessReport:
    errors = [f"Code {c} is both live and retired." for c in sorted(set(register.facts) & set(register.retired))]
    seam_codes = {sf.code for items in register.seams.values() for sf in items}
    errors.extend(
        f"Tombstone {t.code} references missing replacement {t.replaced_by}."
        for t in register.retired.values()
        if t.replaced_by is not None and t.replaced_by not in register.facts
    )
    for claim in register.claims.values():
        for code in claim.codes:
            if code in register.retired:
                errors.append(f"Claim {claim.claim_id} references retired fact {code}.")
            elif code not in register.facts:
                errors.append(f"Claim {claim.claim_id} references unknown fact {code}.")
        if seam_codes:
            errors.extend(
                f"Claim {claim.claim_id} references unknown seam fact {c}."
                for c in claim.cross_codes
                if c not in seam_codes
            )
        if docs_dir is not None and not (docs_dir / claim.page).is_file():
            errors.append(f"Claim {claim.claim_id} points to missing page {claim.page}.")
    return CompletenessReport(ok=not errors, errors=tuple(errors))
