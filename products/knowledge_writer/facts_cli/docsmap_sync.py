"""Docsmap merged-page piece sync, claim section extraction, and register completeness checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .schema import FactsRegister
from .seams import prefix_mismatch_error
from .shards import parse_lines_range


class _PieceLike(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def heading_path(self) -> str: ...

    @property
    def start_line(self) -> int: ...

    @property
    def end_line(self) -> int: ...

    @property
    def text(self) -> str: ...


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


def _ranges_overlap(start_a: int, end_a: int, ranges: Sequence[tuple[int, int]]) -> bool:
    return any(s <= end_a and start_a <= e for s, e in ranges)


def extract_claim_sections(raw_docsmap: Mapping[str, object]) -> dict[str, tuple[str, ...]]:
    """Return claim_id -> non-empty section codes from raw docsmap pieces."""
    out: dict[str, tuple[str, ...]] = {}
    pages = raw_docsmap.get("pages")
    if not isinstance(pages, list):
        return out
    for page_obj in pages:
        pieces = page_obj.get("pieces") if isinstance(page_obj, dict) else None
        if not isinstance(pieces, list):
            continue
        for piece in pieces:
            if not isinstance(piece, dict):
                continue
            ccodes = piece.get("claimCodes")
            raw_secs = piece.get("sections")
            if isinstance(ccodes, list) and ccodes and isinstance(ccodes[0], str) and ccodes[0]:
                if isinstance(raw_secs, list):
                    secs = tuple(str(s) for s in raw_secs if isinstance(s, str) and s)
                    if secs:
                        out[str(ccodes[0])] = secs
    return out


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
        raw_cc = pc.get("claimCodes")
        if not (isinstance(raw_cc, list) and raw_cc):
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


def _resolve_root_for_completeness(facts_dir: Path) -> Path:
    if any((facts_dir / name).exists() for name in ("repos.yml", "public-tools.yml", "data")):
        return facts_dir
    nested = facts_dir / "facts"
    return nested if nested.is_dir() else facts_dir


def validate_register_completeness(
    register: FactsRegister, *, docs_dir: Path | None = None, facts_dir: Path | None = None
) -> CompletenessReport:
    errors = [f"Code {c} is both live and retired." for c in sorted(set(register.facts) & set(register.retired))]
    if facts_dir is not None:
        if (mismatch := prefix_mismatch_error(_resolve_root_for_completeness(facts_dir), register.product)) is not None:
            errors.append(mismatch)
    elif isinstance((cached_mismatch := register.docsmap_meta.get("_prefix_mismatch")), str) and cached_mismatch:
        errors.append(cached_mismatch)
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
