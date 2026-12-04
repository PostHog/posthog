"""MDX piece splitting, markup stripping, base-commit piece diffing, and human drift reconciliation."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from . import limits
from .git_io import (
    collect_changed_doc_paths,
    lcs_matched_target_indices,
    read_text_bounded,
    resolve_git_commit_sha,
    resolve_safe_repo_path,
    run_git_safe,
)
from .schema import Claim, ClaimState, FactsValidationError

MAX_CODE_PLAIN_TEXT_CHARS = 1200

CONTAINER_JSX_RE = re.compile(
    r"^(?:Steps|Step|MultiLanguage|QuestLog|QuestLogItem|Tab(?:\..+)?|OnboardingContentWrapper|OSButtonGroup)$",
    re.IGNORECASE,
)
MEDIA_LINE_RE = re.compile(
    r"^(?:!\[[^\[\]\n]*\]\([^()\n]+\)|<(?:ProductScreenshot|ProductVideo|img|video)\b)",
    re.IGNORECASE,
)
_INLINE_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)([^`]+?)\1(?!`)")
_CODE_SENTINEL_RE = re.compile(r"\x00CODE(\d+)\x00")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_MD_IMAGE_RE = re.compile(r"!\[[^\[\]]*\]\([^()]*\)|<img\b[^<>]*>", re.IGNORECASE)
_MD_LINK_UNWRAP_RE = re.compile(r"\[([^\[\]]*)\]\([^()]*\)")
_JSX_OR_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^<>]*>")
_MD_HEADING_PREFIX_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_MD_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+", re.MULTILINE)
_MD_QUOTE_PREFIX_RE = re.compile(r"^\s*>\s?", re.MULTILINE)
_MD_EMPHASIS_RE = re.compile(r"[*~|]")
_WHITESPACE_RE = re.compile(r"\s+")

_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})")
_IMPORT_EXPORT_RE = re.compile(r"^(?:import|export)\s")
_IMPORT_END_RE = re.compile(r"[;{}]$")
_HEADING_LINE_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_TABLE_DIVIDER_RE = re.compile(r"^\s*\|[\s:-]+\|")
_LIST_ITEM_START_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_LIST_BREAK_RE = re.compile(r"^(?:[-*+]|\d+[.)]|#{1,6}|```|~~~|\||</?[A-Z])\s*")
_PARAGRAPH_BREAK_RE = re.compile(r"^(?:#{1,6}\s|```|~~~|(?:[-*+]|\d+[.)])\s|\||</?[A-Z]|import\s)")
_JSX_CLOSE_LINE_RE = re.compile(r"^</[A-Za-z][A-Za-z0-9_.]*\s*>$")
_JSX_OPEN_TAG_RE = re.compile(r"^<([A-Za-z0-9_.]+)")
_WORD_CLEAN_RE = re.compile(r"[`*_#>\[\]()]")
_WORD_TOK_RE = re.compile(r"[a-z0-9$_.@-]{2,}")
_BACKTICK_ID_RE = re.compile(r"`([^`\n]{2,60})`")
_SUBSTANTIVE_NORM_RE = re.compile(r"[^a-z0-9_$]+")


@dataclass(frozen=True, kw_only=True, slots=True)
class MdxPiece:
    piece_id: str
    page: str
    kind: str
    heading_path: str
    start_line: int
    end_line: int
    text: str
    plain_text: str
    mappable: bool
    pre_state: ClaimState | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class HumanDriftReconciliation:
    reconciled_claims: tuple[Claim, ...]
    retired_claim_ids: tuple[str, ...]
    unmapped_pieces: tuple[MdxPiece, ...]
    exact_same_page: int
    moved_cross_page: int
    human_edited: int


@dataclass(frozen=True, kw_only=True, slots=True)
class DocsPageDiff:
    page: str
    in_docs_roots: bool
    current_pieces: tuple[MdxPiece, ...]
    changed_or_new_pieces: tuple[MdxPiece, ...]
    base_existed: bool
    current_exists: bool


@dataclass(frozen=True, kw_only=True, slots=True)
class DocsBaseDiff:
    docs_base: str
    pages: Mapping[str, DocsPageDiff]


_STRIP_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_MD_IMAGE_RE, " "),
    (_MD_LINK_UNWRAP_RE, r"\1"),
    (_JSX_OR_HTML_TAG_RE, " "),
    (_MD_HEADING_PREFIX_RE, ""),
    (_MD_LIST_PREFIX_RE, ""),
    (_MD_QUOTE_PREFIX_RE, ""),
    (_MD_EMPHASIS_RE, " "),
)


def strip_mdx_markup(text: str) -> str:
    masked_spans: list[str] = []

    def _mask_span(match: re.Match[str]) -> str:
        masked_spans.append(match.group(2).strip())
        return f"\x00CODE{len(masked_spans) - 1}\x00"

    cleaned = _INLINE_CODE_SPAN_RE.sub(_mask_span, text)
    if (comment_end := cleaned.rfind("-->")) != -1:
        cleaned = _HTML_COMMENT_RE.sub(" ", cleaned[: comment_end + 3]) + cleaned[comment_end + 3 :]
    for pat, repl in _STRIP_REPLACEMENTS:
        cleaned = pat.sub(repl, cleaned)
    cleaned = cleaned.replace("`", " ")
    if masked_spans:
        cleaned = _CODE_SENTINEL_RE.sub(
            lambda m: masked_spans[idx] if (idx := int(m.group(1))) < len(masked_spans) else m.group(0),
            cleaned,
        )
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _make_mdx_piece(
    page: str,
    kind: str,
    start_line: int,
    end_line: int,
    raw_chunk: str,
    heading_stack: list[tuple[int, str]],
    *,
    force_structural: bool = False,
) -> MdxPiece | None:
    if not (trimmed := raw_chunk.strip()):
        return None
    plain = trimmed[:MAX_CODE_PLAIN_TEXT_CHARS] if kind == "code" else strip_mdx_markup(trimmed)
    is_media = MEDIA_LINE_RE.match(trimmed) is not None
    is_struct = force_structural or kind in ("frontmatter", "import", "heading") or (not plain and not is_media)
    pre_state = (
        ClaimState.STRUCTURAL
        if (is_struct or (not is_media and len(plain) < 16))
        else (ClaimState.UNVERIFIED if is_media else None)
    )
    return MdxPiece(
        piece_id=f"{page}#L{start_line}-L{end_line}",
        page=page,
        kind=kind,
        heading_path=" > ".join(title for _, title in heading_stack),
        start_line=start_line,
        end_line=end_line,
        text=trimmed,
        plain_text=plain,
        mappable=not is_struct and not is_media and len(plain) >= 16,
        pre_state=pre_state,
    )


def _count_tag_delta(line: str, open_re: re.Pattern[str], close_re: re.Pattern[str]) -> int:
    masked = _INLINE_CODE_SPAN_RE.sub(" ", line)
    opens = sum(1 for m in open_re.finditer(masked) if not m.group(0).rstrip().endswith("/>"))
    return opens - sum(1 for _ in close_re.finditer(masked))


def _scan_jsx_piece(lines: list[str], idx: int) -> tuple[int, bool]:
    trimmed = lines[idx].strip()
    tag_match = _JSX_OPEN_TAG_RE.match(trimmed)
    tag = tag_match.group(1) if tag_match else ""
    open_end = idx
    while (
        open_end + 1 < len(lines)
        and not lines[open_end].strip().endswith(">")
        and not _FENCE_OPEN_RE.match(lines[open_end + 1].strip())
        and lines[open_end + 1].strip() != ""
        and open_end - idx < 20
    ):
        open_end += 1

    if lines[open_end].strip().endswith("/>"):
        return open_end, MEDIA_LINE_RE.match(trimmed) is None
    if not tag or CONTAINER_JSX_RE.match(tag):
        return open_end, True

    open_re = re.compile(rf"<{re.escape(tag)}(?:\s[^<>]*?)?>")
    close_re = re.compile(rf"</{re.escape(tag)}\s*>")
    open_block = "\n".join(lines[idx : open_end + 1])
    depth = max(1, _count_tag_delta(open_block, open_re, close_re))
    if close_re.search(open_block) and _count_tag_delta(open_block, open_re, close_re) <= 0:
        return open_end, False

    in_fence = False
    for cursor in range(open_end + 1, len(lines)):
        cur_trimmed = lines[cursor].strip()
        if _FENCE_OPEN_RE.match(cur_trimmed):
            in_fence = not in_fence
            continue
        if not in_fence:
            depth += _count_tag_delta(cur_trimmed, open_re, close_re)
            if depth <= 0:
                return cursor, False
    return open_end, True


def _consume_fenced_code(lines: list[str], idx: int, fence_token: str) -> int:
    close_re = re.compile(rf"^{re.escape(fence_token[0])}{{{len(fence_token)},}}\s*$")
    end = idx + 1
    while end < len(lines) and not close_re.match(lines[end].strip()):
        end += 1
    return end


def _consume_list_item(lines: list[str], idx: int) -> int:
    end = idx
    while (
        end + 1 < len(lines)
        and lines[end + 1].strip() != ""
        and not _LIST_BREAK_RE.match(lines[end + 1].strip())
        and lines[end + 1].startswith("  ")
    ):
        end += 1
    return end


def _consume_paragraph(lines: list[str], idx: int) -> int:
    end = idx
    while (
        end + 1 < len(lines) and lines[end + 1].strip() != "" and not _PARAGRAPH_BREAK_RE.match(lines[end + 1].strip())
    ):
        end += 1
    return end


def _consume_import_block(lines: list[str], idx: int) -> int:
    end = idx
    while end + 1 < len(lines) and not _IMPORT_END_RE.search(lines[end].strip()) and lines[end + 1].strip():
        end += 1
    return end


@dataclass(frozen=True, kw_only=True, slots=True)
class _ScannedMdxBlock:
    kind: str
    start_line: int
    end_line: int
    raw_chunk: str
    force_structural: bool


def _scanned_block(
    kind: str, start_line: int, end_line: int, raw_chunk: str, *, structural: bool = False
) -> _ScannedMdxBlock:
    return _ScannedMdxBlock(
        kind=kind, start_line=start_line, end_line=end_line, raw_chunk=raw_chunk, force_structural=structural
    )


def _scan_next_mdx_block(lines: list[str], idx: int) -> _ScannedMdxBlock:
    trimmed = lines[idx].strip()
    if _IMPORT_EXPORT_RE.match(trimmed):
        end = _consume_import_block(lines, idx)
        return _scanned_block("import", idx + 1, end + 1, "\n".join(lines[idx : end + 1]), structural=True)
    if (fence := _FENCE_OPEN_RE.match(trimmed)) is not None:
        capped = min(_consume_fenced_code(lines, idx, fence.group(1)) + 1, len(lines))
        return _scanned_block("code", idx + 1, capped, "\n".join(lines[idx:capped]))
    if _LIST_ITEM_START_RE.match(trimmed):
        end = _consume_list_item(lines, idx)
        return _scanned_block("list_item", idx + 1, end + 1, "\n".join(lines[idx : end + 1]))
    if _JSX_CLOSE_LINE_RE.match(trimmed):
        return _scanned_block("jsx", idx + 1, idx + 1, trimmed, structural=True)
    if trimmed.startswith("<") and len(trimmed) > 1 and trimmed[1].isupper():
        end_idx, is_struct = _scan_jsx_piece(lines, idx)
        return _scanned_block("jsx", idx + 1, end_idx + 1, "\n".join(lines[idx : end_idx + 1]), structural=is_struct)
    end = _consume_paragraph(lines, idx)
    return _scanned_block("paragraph", idx + 1, end + 1, "\n".join(lines[idx : end + 1]))


def split_mdx(page: str, raw_text: str) -> tuple[MdxPiece, ...]:
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    pieces: list[MdxPiece] = []
    heading_stack: list[tuple[int, str]] = []
    idx = 0

    def emit(kind: str, s_line: int, e_line: int, chunk: str, *, structural: bool = False) -> None:
        if (
            piece := _make_mdx_piece(page, kind, s_line, e_line, chunk, heading_stack, force_structural=structural)
        ) is not None:
            if len(pieces) >= limits.MAX_MDX_PIECES_PER_PAGE:
                raise FactsValidationError(f"MDX page {page} exceeds {limits.MAX_MDX_PIECES_PER_PAGE} pieces.")
            pieces.append(piece)

    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), len(lines))
        capped = min(end + 1, len(lines))
        emit("frontmatter", 1, capped, "\n".join(lines[:capped]), structural=True)
        idx = end + 1

    while idx < len(lines):
        trimmed = lines[idx].strip()
        if not trimmed:
            idx += 1
        elif (hm := _HEADING_LINE_RE.match(trimmed)) is not None:
            lvl = len(hm.group(1))
            heading_stack = [*[item for item in heading_stack if item[0] < lvl], (lvl, strip_mdx_markup(hm.group(2)))]
            emit("heading", idx + 1, idx + 1, trimmed, structural=True)
            idx += 1
        elif trimmed.startswith("|") and idx + 1 < len(lines) and _TABLE_DIVIDER_RE.match(lines[idx + 1]):
            emit("heading", idx + 1, idx + 2, f"{trimmed}\n{lines[idx + 1].strip()}", structural=True)
            idx += 2
            while idx < len(lines) and lines[idx].strip().startswith("|"):
                emit("table_row", idx + 1, idx + 1, lines[idx].strip())
                idx += 1
        else:
            scanned = _scan_next_mdx_block(lines, idx)
            emit(
                scanned.kind,
                scanned.start_line,
                scanned.end_line,
                scanned.raw_chunk,
                structural=scanned.force_structural,
            )
            idx = scanned.end_line
    return tuple(pieces)


def find_piece_at_line(pieces: Sequence[MdxPiece], line: int) -> MdxPiece | None:
    return next((p for p in pieces if p.start_line <= line <= p.end_line), None) if line >= 1 else None


def is_page_under_docs_roots(page: str, docs_roots: Sequence[str]) -> bool:
    norm = page.strip().strip("/")
    return any((r := root.strip().strip("/")) and (norm == r or norm.startswith(r + "/")) for root in docs_roots)


def has_substantive_text_change(old_text: str, new_text: str) -> bool:
    def _norm(s: str) -> str:
        return " ".join(_SUBSTANTIVE_NORM_RE.sub(" ", strip_mdx_markup(s).lower()).split())

    return _norm(old_text) != _norm(new_text)


def diff_docs_against_base(docs_dir: Path, docs_base: str, docs_roots: Sequence[str]) -> DocsBaseDiff:
    resolved_sha = resolve_git_commit_sha(docs_dir, docs_base, label="docs-base-present")
    pages: dict[str, DocsPageDiff] = {}
    for rel_path in collect_changed_doc_paths(docs_dir, resolved_sha):
        show = run_git_safe(("-C", str(docs_dir), "show", f"{resolved_sha}:{rel_path}"), clean_git_env=True)
        base_existed = show.returncode == 0
        if base_existed and len(show.stdout.encode("utf-8")) > limits.MAX_MDX_FILE_BYTES:
            raise FactsValidationError(f"Base MDX page {rel_path} exceeds {limits.MAX_MDX_FILE_BYTES} bytes.")
        base_pieces = split_mdx(rel_path, show.stdout) if base_existed else ()
        full_path = resolve_safe_repo_path(docs_dir, rel_path)
        current_exists = full_path.is_file()
        curr_text = (
            read_text_bounded(full_path, limits.MAX_MDX_FILE_BYTES, label=f"MDX page {rel_path}")
            if current_exists
            else ""
        )
        curr_pieces = split_mdx(rel_path, curr_text) if current_exists else ()
        matched = lcs_matched_target_indices([p.text for p in base_pieces], [p.text for p in curr_pieces])
        changed = tuple(p for idx, p in enumerate(curr_pieces) if idx not in matched)
        pages[rel_path] = DocsPageDiff(
            page=rel_path,
            in_docs_roots=is_page_under_docs_roots(rel_path, docs_roots),
            current_pieces=curr_pieces,
            changed_or_new_pieces=changed,
            base_existed=base_existed,
            current_exists=current_exists,
        )
    return DocsBaseDiff(docs_base=resolved_sha, pages=pages)


def _norm_identity(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", strip_mdx_markup(text)).strip().lower()


def _jaccard(set_a: frozenset[str], set_b: frozenset[str]) -> float:
    return (
        1.0
        if (not set_a and not set_b)
        else (0.0 if not set_a or not set_b else len(set_a & set_b) / len(set_a | set_b))
    )


_SoftSig = tuple[frozenset[str], frozenset[str], frozenset[str]]


def _soft_sig(raw: str) -> _SoftSig:
    words = _WORD_TOK_RE.findall(_WORD_CLEAN_RE.sub(" ", strip_mdx_markup(raw).lower()))
    return (
        frozenset(words),
        frozenset(f"{words[i]} {words[i + 1]}" for i in range(len(words) - 1)),
        frozenset(m.group(1).lower() for m in _BACKTICK_ID_RE.finditer(raw)),
    )


def _sig_similarity(sig_a: _SoftSig, sig_b: _SoftSig) -> float:
    uni_a, bi_a, ids_a = sig_a
    uni_b, bi_b, ids_b = sig_b
    if not uni_a or not uni_b:
        return 0.0
    uni = _jaccard(uni_a, uni_b)
    bi = _jaccard(bi_a, bi_b) if bi_a and bi_b else uni
    return min(1.0, 0.6 * uni + 0.4 * bi + (0.2 * _jaccard(ids_a, ids_b) if ids_a and ids_b else 0.0))


def _best_soft_match(
    claim: Claim,
    next_pieces: Sequence[MdxPiece],
    piece_sigs: Mapping[str, _SoftSig],
    used_piece_ids: set[str],
) -> MdxPiece | None:
    claim_sig = _soft_sig(claim.text)
    best_piece, best_score = None, 0.0
    for piece in next_pieces:
        if not piece.mappable or piece.piece_id in used_piece_ids:
            continue
        threshold = 0.36 if piece.page == claim.page else 0.65
        if (sim := _sig_similarity(claim_sig, piece_sigs[piece.piece_id])) >= threshold and sim > best_score:
            best_piece, best_score = piece, sim
    return best_piece


def _anchor_exact_claim(claim: Claim, hit: MdxPiece, *, same_page: bool) -> Claim:
    return replace(
        claim,
        page=hit.page,
        line=hit.start_line,
        end_line=hit.end_line,
        heading_path=hit.heading_path,
        page_url=claim.page_url if same_page else "",
    )


def reconcile_human_mdx(
    prev_claims: Sequence[Claim], next_pieces: Sequence[MdxPiece], *, docs_commit: str | None = None
) -> HumanDriftReconciliation:
    _ = docs_commit
    used: set[str] = set()
    by_norm: dict[str, list[MdxPiece]] = {}
    for piece in next_pieces:
        if piece.mappable and (norm := _norm_identity(piece.text)):
            by_norm.setdefault(norm, []).append(piece)

    matched: dict[str, Claim] = {}
    unmatched: list[Claim] = []
    exact_same = moved_cross = human_edited = 0
    for claim in prev_claims:
        cands = [p for p in by_norm.get(_norm_identity(claim.text), ()) if p.piece_id not in used]
        if (same_hit := next((p for p in cands if p.page == claim.page), None)) is not None:
            used.add(same_hit.piece_id)
            exact_same += 1
            matched[claim.claim_id] = _anchor_exact_claim(claim, same_hit, same_page=True)
        elif cands:
            used.add(cands[0].piece_id)
            moved_cross += 1
            matched[claim.claim_id] = _anchor_exact_claim(claim, cands[0], same_page=False)
        else:
            unmatched.append(claim)

    piece_sigs = {p.piece_id: _soft_sig(p.text) for p in next_pieces if p.mappable} if unmatched else {}
    retired_ids: list[str] = []
    for claim in unmatched:
        if (best := _best_soft_match(claim, next_pieces, piece_sigs, used)) is not None:
            used.add(best.piece_id)
            human_edited += 1
            matched[claim.claim_id] = replace(
                _anchor_exact_claim(claim, best, same_page=best.page == claim.page),
                state=ClaimState.UNVERIFIED_HUMAN,
                text=best.text,
                prev_state=claim.state,
            )
        else:
            retired_ids.append(claim.claim_id)

    return HumanDriftReconciliation(
        reconciled_claims=tuple(matched[c.claim_id] for c in prev_claims if c.claim_id in matched),
        retired_claim_ids=tuple(retired_ids),
        unmapped_pieces=tuple(p for p in next_pieces if p.mappable and p.piece_id not in used),
        exact_same_page=exact_same,
        moved_cross_page=moved_cross,
        human_edited=human_edited,
    )
