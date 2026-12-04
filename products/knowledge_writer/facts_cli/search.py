"""Pure-Python stdlib BM25 + exact-symbol scorer and impact resolver (zero SQLite)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from .schema import Fact, FactsRegister, FactState, ImpactOutput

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
    "(!?)\\[([^\\]]*)\\]\\(\\s*<?(?:https?://|mailto:|/|#|(?:\\.\\.?/))(?:\\([^)\\n]*\\)|[^)\\n])*\\)", re.IGNORECASE
)
DOCS_HREF_RE = re.compile("\\b(?:href|to)=[\\\"'](?:https?://[^\\\"']*/docs/|/docs/)[^\\\"']*[\\\"']", re.IGNORECASE)
COMMA_NUM_RE = re.compile("(?<![a-zA-Z0-9_.])[1-9]\\d{0,2}(?:,\\d{3})+(?![0-9_])")
UNDERSCORE_NUM_RE = re.compile("(?<![a-zA-Z0-9_.])\\d+(?:_\\d+)+(?![a-zA-Z0-9_])")
LIST_MARKER_RE = re.compile("^\\s*\\d+[.)]\\s+", re.MULTILINE)
_BACKTICK_SPAN_RE = re.compile("`([^`\\n]{1,80})`")
_ROUTE_OR_PATH_RE = re.compile(
    "(?:https?://[^/\\s'\\\"`)]+)?(/[A-Za-z0-9_/:.{}-]{3,})|(?<![:/A-Za-z0-9_])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){2,})"
)
_IDENTIFIER_RE = re.compile(
    "\\$[A-Za-z0-9_]{2,}|\\b(?:[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+|[A-Za-z][a-z0-9]*[A-Z][A-Za-z0-9]*|[a-z][a-z0-9]*(?:-[a-z0-9]+)+)\\b"
)
_NUMBER_TOKEN_RE = re.compile("(?<![A-Za-z0-9_.])\\d+(?:\\.\\d+)?(?![A-Za-z0-9_.])")
_CAMEL_LOWER_UPPER_RE = re.compile("([a-z0-9])([A-Z])")
_CAMEL_ACRONYM_RE = re.compile("([A-Z]+)([A-Z][a-z])")
_NON_ALNUM_RE = re.compile("[^a-z0-9]+")
_GENERAL_WORD_RE = re.compile("[a-z0-9_$]+")
_FACT_CODE_QUERY_RE = re.compile("[A-Z0-9]+(?:-[A-Z0-9]+){2,}-\\d+")
_BACKTICK_INNER_SPLIT_RE = re.compile("[\\s(),;:=]+")
_BM25_K1 = 1.5
_BM25_B = 0.75


def split_compound_words(raw: str) -> tuple[str, ...]:
    raise NotImplementedError


def _normalize_query_source(text: str) -> str:
    raise NotImplementedError


def _collect_backtick_tokens(src: str, out: list[str], seen: set[str]) -> None:
    raise NotImplementedError


def _collect_route_tokens(src: str, out: list[str], seen: set[str]) -> None:
    raise NotImplementedError


class QueryTokens(NamedTuple):
    exact_ids: tuple[str, ...]
    general_words: tuple[str, ...]


def extract_query_tokens(text: str) -> QueryTokens:
    raise NotImplementedError


def _compile_term_word_re(term: str) -> re.Pattern[str]:
    raise NotImplementedError


def _count_doc_query_terms(
    query_terms: tuple[str, ...],
    word_res: Mapping[str, re.Pattern[str]],
    has_num_term: bool,
    cand: tuple[str, int, str, str, str, str, str, str, int],
) -> dict[str, int]:
    raise NotImplementedError


def _route_substring_bonus(route_subs: tuple[str, ...], pk: str, path: str, quote: str, summary: str) -> float:
    raise NotImplementedError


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
    raise NotImplementedError


def _score_candidates_bm25(
    query_terms: tuple[str, ...],
    exact_low: set[str],
    route_subs: tuple[str, ...],
    total_docs: int,
    avg_len: float,
    candidates: list[tuple[str, int, str, str, str, str, str, str, int]],
) -> dict[str, tuple[float, int]]:
    raise NotImplementedError


def _search_needles(query_terms: Sequence[str]) -> tuple[str, ...]:
    raise NotImplementedError


def search_fact_rows(
    rows_by_code: Mapping[str, Sequence[Mapping[str, object]]],
    query_text: str,
    *,
    surfaces: tuple[str, ...] = (),
    states: tuple[FactState, ...] = (),
    limit: int = 20,
) -> tuple[str, ...]:
    raise NotImplementedError


def search_facts(
    facts_or_register: FactsRegister | Mapping[str, Fact],
    query_text: str,
    *,
    surfaces: tuple[str, ...] = (),
    states: tuple[FactState, ...] = (),
    limit: int = 20,
) -> tuple[Fact, ...]:
    raise NotImplementedError


def compute_impact(register: FactsRegister, codes: Sequence[str]) -> ImpactOutput:
    raise NotImplementedError
