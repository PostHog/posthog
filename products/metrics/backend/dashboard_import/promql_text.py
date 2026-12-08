"""Small PromQL text tools for the dashboard import.

This is not a full parser. It knows tokens, strings, selectors, ranges and label lists. That is enough to
find the metric names in an expression and to edit Grafana range variables without changing anything else.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Literal

import re2

from posthog.dataclasses import frozen

from products.metrics.backend.promql import CLAUSE_LABEL

TokenKind = Literal["space", "string", "number", "ident", "variable", "punct"]

MAX_CARRIED_TOKENS = 1000
MAX_CARRIED_CHARACTERS = 16_000
_CARRIED_CONTEXT = 2

_TOKEN_RE = re.compile(
    r"""
    (?P<space>\s+|\#[^\n]*)
  | (?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`[^`]*`)
  | (?P<number>(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?(?:[a-zA-Z]+\d*)*)
  | (?P<ident>[a-zA-Z_:][a-zA-Z0-9_:]*)
  | (?P<variable>\$\{[^}]*\}|\$[a-zA-Z_][a-zA-Z0-9_]*)
  | (?P<punct>=~|!~|!=|==|>=|<=|.)
    """,
    re.VERBOSE | re.DOTALL,
)

AGGREGATORS = frozenset(
    {
        "sum",
        "avg",
        "count",
        "min",
        "max",
        "stddev",
        "stdvar",
        "topk",
        "bottomk",
        "quantile",
        "count_values",
        "group",
        "limitk",
        "limit_ratio",
    }
)
GROUPING_KEYWORDS = frozenset({"by", "without", "on", "ignoring", "group_left", "group_right"})
KEYWORDS = GROUPING_KEYWORDS | {"bool", "and", "or", "unless", "offset", "atan2", "inf", "nan"}

# Grafana fills these per panel. PostHog runs a range-less rate or increase over the query step,
# which is what `$__rate_interval` and `$__interval` stand for. The PromQL runner fills `$__range`.
_STEP_RANGE_VARIABLE = re.compile(r"^\$\{?__(rate_interval|interval|auto)\}?$")

_LOGQL_PIPELINE = re.compile(
    r"\}\s*(?:\|=|!=|\|~|!~|\|\s*(?:json|logfmt|pattern|regexp|unpack|line_format|label_format|unwrap|drop|keep|decolorize)\b)"
)


@frozen
class Token:
    kind: TokenKind
    text: str
    start: int
    end: int


def tokenize(expr: str) -> list[Token]:
    tokens: list[Token] = []
    for match in _TOKEN_RE.finditer(expr):
        kind = match.lastgroup
        assert kind is not None
        tokens.append(Token(kind=kind, text=match.group(), start=match.start(), end=match.end()))  # type: ignore[arg-type]
    return tokens


def _significant(tokens: list[Token]) -> list[Token]:
    return [token for token in tokens if token.kind != "space"]


def _closing_index(tokens: list[Token], open_index: int, opener: str, closer: str) -> int:
    depth = 0
    for index in range(open_index, len(tokens)):
        token = tokens[index]
        if token.kind != "punct":
            continue
        if token.text == opener:
            depth += 1
        elif token.text == closer:
            depth -= 1
            if depth == 0:
                return index
    return len(tokens) - 1


def unquote(literal: str) -> str:
    if literal.startswith("`"):
        return literal[1:-1]
    body = literal[1:-1]
    return re.sub(r"\\(.)", r"\1", body)


def _split_elements(tokens: list[Token]) -> list[list[Token]]:
    elements: list[list[Token]] = [[]]
    for token in tokens:
        if token.kind == "punct" and token.text == ",":
            elements.append([])
        else:
            elements[-1].append(token)
    return [element for element in elements if element]


def _selector_metric_name(element: list[Token]) -> str | None:
    # A quoted name on its own is the UTF-8 selector form for a dotted OTel name: {"http.server.duration"}.
    if len(element) == 1 and element[0].kind == "string":
        return unquote(element[0].text)
    if (
        len(element) == 3
        and element[0].kind in ("ident", "string")
        and element[1].text == "="
        and element[2].kind == "string"
    ):
        label = element[0].text if element[0].kind == "ident" else unquote(element[0].text)
        if label == "__name__":
            return unquote(element[2].text)
    return None


def metric_names(expr: str) -> list[str]:
    """The metric names an expression selects, in order, without duplicates."""
    tokens = _significant(tokenize(expr))
    names: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if token.kind == "punct" and token.text == "[":
            index = _closing_index(tokens, index, "[", "]") + 1
            continue
        if token.kind == "punct" and token.text == "{":
            end = _closing_index(tokens, index, "{", "}")
            for element in _split_elements(tokens[index + 1 : end]):
                name = _selector_metric_name(element)
                if name:
                    names.append(name)
            index = end + 1
            continue
        if token.kind == "ident":
            lowered = token.text.lower()
            calls = following is not None and following.kind == "punct" and following.text == "("
            if lowered in GROUPING_KEYWORDS and calls:
                index = _closing_index(tokens, index + 1, "(", ")") + 1
                continue
            if not calls and lowered not in AGGREGATORS and lowered not in KEYWORDS:
                names.append(token.text)
        index += 1
    return list(dict.fromkeys(names))


def strip_grafana_ranges(expr: str) -> str:
    """Remove `[$__rate_interval]` and `[$__interval]` windows from range functions."""
    tokens = tokenize(expr)
    removals: list[tuple[int, int]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == "punct" and token.text == "[":
            end = _closing_index(tokens, index, "[", "]")
            inner = expr[token.end : tokens[end].start].strip()
            if _STEP_RANGE_VARIABLE.match(inner):
                removals.append((token.start, tokens[end].end))
            index = end + 1
            continue
        index += 1
    rewritten = expr
    for start, end in reversed(removals):
        rewritten = rewritten[:start] + rewritten[end:]
    return rewritten


def drop_match_all_matchers(expr: str) -> str:
    """Remove `label=~".*"` matchers, which Grafana writes for a variable set to All."""
    tokens = tokenize(expr)
    edits: list[tuple[int, int, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == "punct" and token.text == "{":
            end = _closing_index(tokens, index, "{", "}")
            elements = _split_elements(_significant(tokens[index + 1 : end]))
            kept = [element for element in elements if not _matches_everything(element)]
            if len(kept) != len(elements):
                inner = ", ".join(expr[element[0].start : element[-1].end] for element in kept)
                previous = _previous_significant(tokens, index)
                if not inner and previous is not None and _is_metric_name(previous):
                    edits.append((token.start, tokens[end].end, ""))
                elif previous is None or not _is_metric_name(previous):
                    # PromQL rejects a selector without a metric name when every matcher accepts an empty label.
                    if all(_accepts_empty(element) for element in kept):
                        inner = ", ".join(['__name__=~".+"', *([inner] if inner else [])])
                    edits.append((token.end, tokens[end].start, inner))
                else:
                    edits.append((token.end, tokens[end].start, inner))
            index = end + 1
            continue
        index += 1
    rewritten = expr
    for start, end, replacement in reversed(edits):
        rewritten = rewritten[:start] + replacement + rewritten[end:]
    return rewritten


def _accepts_empty(element: list[Token]) -> bool:
    if len(element) != 3 or element[2].kind != "string" or element[1].text not in ("=", "!=", "=~", "!~"):
        return False
    value = unquote(element[2].text)
    if element[1].text in ("=", "!="):
        return (value == "") == (element[1].text == "=")
    try:
        matches_empty = re2.fullmatch(value, "") is not None
    except re2.error:
        return False
    return matches_empty == (element[1].text == "=~")


def _is_metric_name(token: Token) -> bool:
    return token.kind == "ident" and token.text.lower() not in KEYWORDS


def _previous_significant(tokens: list[Token], index: int) -> Token | None:
    for previous in reversed(tokens[:index]):
        if previous.kind != "space":
            return previous
    return None


def _matches_everything(element: list[Token]) -> bool:
    return (
        len(element) == 3
        and element[1].text == "=~"
        and element[2].kind == "string"
        and unquote(element[2].text) in (".*", "^.*$")
    )


def combine_targets(targets: list[tuple[str, str]]) -> str:
    """Join several query targets into one expression, keeping their series apart with the clause label.

    It uses the same convention as the PromQL editor, so each series shows the target's clause name.
    """
    if len(targets) == 1:
        return targets[0][1]
    labelled = [f'label_replace({expr}, "{CLAUSE_LABEL}", "{clause}", "", "")' for clause, expr in targets]
    return " or ".join(labelled)


def carry_variable_references(unchanged: str, templated: str, edited: str) -> str | None:
    """Put the variable references of `templated` into `edited`, an edit of `unchanged`.

    `templated` is `unchanged` with variable references in place of their values. None when the edit changes
    a place where a value went in or the tokens around it, or when the expressions are too long to compare.
    """
    if edited == unchanged:
        return templated
    if max(len(unchanged), len(templated), len(edited)) > MAX_CARRIED_CHARACTERS:
        return None
    original, with_references, changed = (_significant(tokenize(expr)) for expr in (unchanged, templated, edited))
    if max(len(original), len(with_references), len(changed)) > MAX_CARRIED_TOKENS:
        return None
    original_texts = [token.text for token in original]
    sites = [
        opcode
        for opcode in SequenceMatcher(
            None, original_texts, [token.text for token in with_references], autojunk=False
        ).get_opcodes()
        if opcode[0] != "equal"
    ]
    blocks = SequenceMatcher(
        None, original_texts, [token.text for token in changed], autojunk=False
    ).get_matching_blocks()
    replacements: list[tuple[int, int, str]] = []
    for _tag, i1, i2, j1, j2 in sites:
        # The label name and the operator before a value must also be unchanged, so a value that the edit moved
        # to another label does not get the reference.
        first, last = max(0, i1 - _CARRIED_CONTEXT), min(len(original), i2 + (i1 == i2))
        block = next((block for block in blocks if block.a <= first and last <= block.a + block.size), None)
        if j1 == j2 or block is None:
            return None
        k1 = block.b + i1 - block.a
        if i1 == i2 == len(original) and k1 < len(changed):
            return None
        if i1 == i2:
            # A matcher that matches everything is left out of `unchanged`, but `templated` keeps its reference.
            end = with_references[j2].start if j2 < len(with_references) else len(templated)
            start = changed[k1].start if k1 < len(changed) else len(edited)
            replacements.append((start, start, templated[with_references[j1].start : end]))
        else:
            text = templated[with_references[j1].start : with_references[j2 - 1].end]
            replacements.append((changed[k1].start, changed[k1 + i2 - i1 - 1].end, text))
    for start, end, text in reversed(replacements):
        edited = edited[:start] + text + edited[end:]
    return edited


def looks_like_logql(expr: str) -> bool:
    return bool(_LOGQL_PIPELINE.search(expr))
