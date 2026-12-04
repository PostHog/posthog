"""Pure-Python stdlib BM25 + exact-symbol scorer and impact resolver (zero SQLite)."""

from __future__ import annotations

import re
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from . import limits
from .schema import Fact, FactsRegister, FactState, ImpactClaimHit, ImpactOutput, ImpactPage, ImpactSeamHit, SeamFact

STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "your",
        "posthog",
        "can",
        "are",
        "you",
        "when",
        "how",
        "use",
        "using",
        "not",
        "only",
        "also",
        "will",
        "have",
        "has",
        "been",
        "does",
        "true",
        "false",
        "null",
        "none",
        "more",
        "all",
        "any",
        "each",
        "other",
        "than",
        "then",
        "they",
        "their",
        "what",
        "which",
    }
)

MD_LINK_RE = re.compile(
    r"(!?)\[([^\[\]\n]*)\]\(\s*<?(?:https?://|mailto:|/|#|(?:\.\.?/))(?:\([^()\n]*\)|[^()\n])*\)",
    re.IGNORECASE,
)
DOCS_HREF_RE = re.compile(r"\b(?:href|to)=[\"'](?:https?://[^\"']*/docs/|/docs/)[^\"']*[\"']", re.IGNORECASE)
COMMA_NUM_RE = re.compile(r"(?<![a-zA-Z0-9_.])[1-9]\d{0,2}(?:,\d{3})+(?![0-9_])")
UNDERSCORE_NUM_RE = re.compile(r"(?<![a-zA-Z0-9_.])\d+(?:_\d+)+(?![a-zA-Z0-9_])")
LIST_MARKER_RE = re.compile(r"^\s*\d+[.)]\s+", re.MULTILINE)

_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]{1,80})`")
_ROUTE_OR_PATH_RE = re.compile(
    r"(?:https?://[^/\s'\"`)]+)?(/[A-Za-z0-9_/:.{}-]{3,})"
    r"|(?<![:/A-Za-z0-9_.-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){2,})"
)
_IDENTIFIER_RE = re.compile(
    r"\$[A-Za-z0-9_]{2,}"
    r"|\b(?:[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+|[A-Za-z][a-z0-9]*[A-Z][A-Za-z0-9]*|[a-z][a-z0-9]*(?:-[a-z0-9]+)+)\b"
)
_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_.])")

_CAMEL_LOWER_UPPER_RE = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_ACRONYM_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_GENERAL_WORD_RE = re.compile(r"[a-z0-9_$]+")
_FACT_CODE_QUERY_RE = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+){2,}-\d+")
_BACKTICK_INNER_SPLIT_RE = re.compile(r"[\s(),;:=]+")

_BM25_K1 = 1.5
_BM25_B = 0.75


def split_compound_words(raw: str) -> tuple[str, ...]:
    expanded = _CAMEL_LOWER_UPPER_RE.sub(r"\1 \2", raw or "")
    expanded = _CAMEL_ACRONYM_RE.sub(r"\1 \2", expanded).lower()
    words: list[str] = []
    seen: set[str] = set()
    for word in _NON_ALNUM_RE.sub(" ", expanded).split():
        if len(word) >= 3 and word not in STOP_WORDS and word not in seen:
            seen.add(word)
            words.append(word)
    return tuple(words)


def _normalize_query_source(text: str) -> str:
    without_links = MD_LINK_RE.sub(lambda m: " " if m.group(1) else m.group(2), text or "")
    without_hrefs = DOCS_HREF_RE.sub(" ", without_links)
    no_commas = COMMA_NUM_RE.sub(lambda m: m.group(0).replace(",", ""), without_hrefs)
    no_underscores = UNDERSCORE_NUM_RE.sub(lambda m: m.group(0).replace("_", ""), no_commas)
    return LIST_MARKER_RE.sub(" ", no_underscores)


def _collect_backtick_tokens(src: str, out: list[str], seen: set[str]) -> None:
    for match in _BACKTICK_SPAN_RE.finditer(src):
        for part in _BACKTICK_INNER_SPLIT_RE.split(match.group(1).strip()):
            clean = part.strip("'\" ")
            if len(clean) >= 2 and clean not in seen:
                seen.add(clean)
                out.append(clean)


def _collect_route_tokens(src: str, out: list[str], seen: set[str]) -> None:
    for match in _ROUTE_OR_PATH_RE.finditer(src):
        raw = (match.group(1) or match.group(2) or "").rstrip(".:-")
        if len(raw) >= 4 and not raw.lower().startswith("/docs") and raw not in seen:
            seen.add(raw)
            out.append(raw)


class QueryTokens(NamedTuple):
    exact_ids: tuple[str, ...]
    general_words: tuple[str, ...]


def extract_query_tokens(text: str) -> QueryTokens:
    src = _normalize_query_source((text or "")[: limits.MAX_QUERY_TEXT_CHARS])
    exact_list: list[str] = []
    seen_exact: set[str] = set()

    _collect_backtick_tokens(src, exact_list, seen_exact)
    _collect_route_tokens(src, exact_list, seen_exact)
    for pattern in (_IDENTIFIER_RE, _NUMBER_TOKEN_RE):
        for match in pattern.finditer(src):
            tok = match.group(0)
            if tok not in seen_exact:
                seen_exact.add(tok)
                exact_list.append(tok)

    general_list: list[str] = []
    seen_gen: set[str] = set()
    for tok in (*_GENERAL_WORD_RE.findall(src.lower()), *split_compound_words(src)):
        if (len(tok) >= 3 or tok.isdigit()) and tok not in STOP_WORDS and tok not in seen_gen:
            seen_gen.add(tok)
            general_list.append(tok)
    return QueryTokens(exact_ids=tuple(exact_list[:24]), general_words=tuple(general_list[:36]))


def _compile_term_word_re(term: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9_$]){re.escape(term)}(?![a-z0-9_])")


def _count_doc_query_terms(
    query_terms: tuple[str, ...],
    word_res: Mapping[str, re.Pattern[str]],
    has_num_term: bool,
    cand: tuple[str, int, str, str, str, str, str, str, int],
) -> dict[str, int]:
    _code, _idx, sym, pk, path, quote, summary, flag, _dlen = cand
    norm_quote = (
        UNDERSCORE_NUM_RE.sub(lambda m: m.group(0).replace("_", ""), quote) if has_num_term and "_" in quote else quote
    )
    counts: dict[str, int] = {}
    for raw_val, weight in ((sym, 6), (pk, 8), (norm_quote, 4), (summary, 3), (path, 2), (flag, 1)):
        if not raw_val:
            continue
        low = raw_val.lower()
        sub_w = max(1, weight // 2)
        for term in query_terms:
            if term not in low:
                continue
            occ = low.count(term)
            whole = len(word_res[term].findall(low))
            pts = whole * weight + max(0, occ - whole) * sub_w
            if pts > 0:
                counts[term] = counts.get(term, 0) + pts
    return counts


def _route_substring_bonus(route_subs: tuple[str, ...], pk: str, path: str, quote: str, summary: str) -> float:
    pk_low, path_low, quote_low, sum_low = pk.lower(), path.lower(), quote.lower(), summary.lower()
    bonus = 0.0
    for sub in route_subs:
        if pk_low and sub in pk_low:
            bonus += 22.0
        elif sub in path_low:
            bonus += 16.0
        elif sub in quote_low or sub in sum_low:
            bonus += 12.0
    return bonus


def _score_single_candidate(
    query_terms: Sequence[str],
    exact_low: set[str],
    route_subs: tuple[str, ...],
    total_docs: int,
    avg_len: float,
    df: Mapping[str, int],
    cand: tuple[str, int, str, str, str, str, str, str, int],
    counter: Mapping[str, int],
) -> float:
    _code, _f_idx, sym, pk, path, quote, summary, _flag, doc_len = cand
    norm_len = (1.0 - _BM25_B) + _BM25_B * (doc_len / max(1.0, avg_len))
    bm25 = 0.0
    for term in query_terms:
        tf = float(counter.get(term, 0))
        if tf > 0.0:
            term_df = df.get(term, 0)
            idf = math.log(1.0 + (total_docs - term_df + 0.5) / (term_df + 0.5))
            boost = 1.6 if term in exact_low else 1.0
            bm25 += boost * idf * (tf * (_BM25_K1 + 1.0)) / (tf + _BM25_K1 * norm_len)
    sym_low = sym.lower()
    if sym_low in exact_low or sym_low.rsplit(".", 1)[-1] in exact_low or (pk and pk.lower() in exact_low):
        bm25 += 18.0
    return bm25 + _route_substring_bonus(route_subs, pk, path, quote, summary)


def _score_candidates_bm25(
    query_terms: tuple[str, ...],
    exact_low: set[str],
    route_subs: tuple[str, ...],
    total_docs: int,
    avg_len: float,
    candidates: list[tuple[str, int, str, str, str, str, str, str, int]],
) -> dict[str, tuple[float, int]]:
    if not candidates or not query_terms:
        return {}
    word_res = {term: _compile_term_word_re(term) for term in query_terms}
    has_num = any(term.isdigit() and len(term) >= 4 for term in query_terms)
    doc_counters = [_count_doc_query_terms(query_terms, word_res, has_num, cand) for cand in candidates]
    df: Counter[str] = Counter(term for counter in doc_counters for term in counter)
    best_by_code: dict[str, tuple[float, int]] = {}
    for cand, counter in zip(candidates, doc_counters, strict=True):
        bm25 = _score_single_candidate(query_terms, exact_low, route_subs, total_docs, avg_len, df, cand, counter)
        if bm25 <= 0.0:
            continue
        code, f_idx = cand[0], cand[1]
        prev = best_by_code.get(code)
        if prev is None or bm25 > prev[0] or (bm25 == prev[0] and f_idx < prev[1]):
            best_by_code[code] = (bm25, f_idx)
    return best_by_code


def _search_needles(query_terms: Sequence[str]) -> tuple[str, ...]:
    needles: list[str] = []
    for term in query_terms:
        needles.append(term)
        if term.isdigit() and 4 <= len(term) <= limits.MAX_NUMERIC_NEEDLE_DIGITS:
            val = int(term)
            needles.extend((f"{val:_}", f"{val:,}"))
    return tuple(dict.fromkeys(needles))


def search_fact_rows(
    rows_by_code: Mapping[str, Sequence[Mapping[str, object]]],
    query_text: str,
    *,
    surfaces: tuple[str, ...] = (),
    states: tuple[FactState, ...] = (),
    limit: int = 20,
) -> tuple[str, ...]:
    bounded_query = (query_text or "")[: limits.MAX_QUERY_TEXT_CHARS]
    capped_limit = max(1, min(limit, limits.MAX_QUERY_LIMIT))
    surf_filter = {s.lower() for s in surfaces}
    state_filter = {s.value for s in states}
    exact_ids, general_terms = extract_query_tokens(bounded_query)
    exact_low = {eid.lower() for eid in exact_ids if len(eid) >= 2}
    query_terms = tuple(dict.fromkeys([*(e.lower() for e in exact_ids), *general_terms]))[:32]
    route_subs = tuple(eid.rstrip("/").lower() for eid in exact_ids if "/" in eid and len(eid) >= 4)
    needles = _search_needles(query_terms)

    direct_codes = set(_FACT_CODE_QUERY_RE.findall(bounded_query.upper()))
    candidates: list[tuple[str, int, str, str, str, str, str, str, int]] = []
    direct_hits: dict[str, tuple[float, int]] = {}
    total_docs = 0
    total_chars = 0

    for code, code_rows in rows_by_code.items():
        if not code_rows:
            continue
        first = code_rows[0]
        state_str = str(first.get("state") or "fresh")
        if state_str == FactState.RETIRED.value or (state_filter and state_str not in state_filter):
            continue
        surf_low = str(first.get("surface") or "API").lower()
        if surf_filter and surf_low not in surf_filter:
            continue
        if code in direct_codes:
            first_idx = first.get("fact_idx")
            direct_hits[code] = (100.0, first_idx if isinstance(first_idx, int) else 0)
        for row in code_rows:
            sym = str(row.get("symbol") or "")
            pk = str(row.get("port_key") or "")
            path = str(row.get("path") or "")
            quote = str(row.get("quote") or "")
            summary = str(row.get("claim") or "")
            flag = str(row.get("feature_flags") or "")
            blob_low = f"{sym} {pk} {path} {quote} {summary} {flag}".lower()
            dlen = len(blob_low)
            total_docs += 1
            total_chars += dlen
            if needles and any(n in blob_low for n in needles):
                row_idx = row.get("fact_idx")
                f_idx = row_idx if isinstance(row_idx, int) else total_docs
                candidates.append((code, f_idx, sym, pk, path, quote, summary, flag, dlen))

    avg_len = (total_chars / total_docs) if total_docs else 1.0
    scored = _score_candidates_bm25(query_terms, exact_low, route_subs, max(1, total_docs), avg_len, candidates)
    for d_code, (d_score, d_idx) in direct_hits.items():
        prev = scored.get(d_code)
        scored[d_code] = (prev[0] + d_score, prev[1]) if prev is not None else (d_score, d_idx)

    ranked = sorted(scored.items(), key=lambda kv: (-kv[1][0], kv[1][1], kv[0]))
    return tuple(code for code, _ in ranked[:capped_limit])


def search_facts(
    facts_or_register: FactsRegister | Mapping[str, Fact],
    query_text: str,
    *,
    surfaces: tuple[str, ...] = (),
    states: tuple[FactState, ...] = (),
    limit: int = 20,
) -> tuple[Fact, ...]:
    facts = facts_or_register.facts if isinstance(facts_or_register, FactsRegister) else facts_or_register
    rows_by_code: dict[str, list[Mapping[str, object]]] = {}
    for seq, (code, fact) in enumerate(facts.items()):
        pins = fact.pins or ()
        pk_val = " ".join(pt.key for pt in fact.ports if pt.key)
        if pins:
            rows_by_code[code] = [
                {
                    "fact_idx": seq,
                    "fact_code": code,
                    "state": fact.state.value,
                    "surface": fact.surface,
                    "symbol": p.symbol,
                    "port_key": pk_val,
                    "path": p.path,
                    "quote": p.quote,
                    "claim": fact.summary,
                    "feature_flags": fact.flag or "",
                }
                for p in pins
            ]
        else:
            rows_by_code[code] = [
                {
                    "fact_idx": seq,
                    "fact_code": code,
                    "state": fact.state.value,
                    "surface": fact.surface,
                    "symbol": "",
                    "port_key": pk_val,
                    "path": "",
                    "quote": "",
                    "claim": fact.summary,
                    "feature_flags": fact.flag or "",
                }
            ]
    matched_codes = search_fact_rows(rows_by_code, query_text, surfaces=surfaces, states=states, limit=limit)
    return tuple(facts[code] for code in matched_codes if code in facts)


def compute_impact(register: FactsRegister, codes: Sequence[str]) -> ImpactOutput:
    target_codes = set(codes)
    claims_by_page: dict[str, list[ImpactClaimHit]] = {}
    referenced_seams: set[str] = set()

    for claim in sorted(register.claims.values(), key=lambda c: (c.page, c.line, c.claim_id)):
        if not (set(claim.codes) & target_codes):
            continue
        claims_by_page.setdefault(claim.page, []).append(
            ImpactClaimHit(
                claim_id=claim.claim_id,
                line=claim.line,
                state=claim.state,
                text=claim.text,
                codes=claim.codes,
                cross_codes=claim.cross_codes,
            )
        )
        referenced_seams.update(claim.cross_codes)

    seam_lookup: dict[str, SeamFact] = {sf.code: sf for items in register.seams.values() for sf in items}
    seam_hits = tuple(
        ImpactSeamHit(
            product=seam_lookup[sc].product,
            code=seam_lookup[sc].code,
            summary=seam_lookup[sc].summary,
        )
        for sc in sorted(referenced_seams)
        if sc in seam_lookup
    )
    pages = tuple(ImpactPage(page=page_path, claims=tuple(hits)) for page_path, hits in sorted(claims_by_page.items()))
    return ImpactOutput(pages=pages, seams=seam_hits)
