"""
Distinct interaction signatures from `$autocapture` events.

A signature is the stable part of an element chain plus the page it was clicked on. Thousands of clicks
on one button collapse into one row, so the later embedding, clustering and labeling steps run per element.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import apply_path_cleaning
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.dataclasses import frozen
from posthog.models.element.element import wanted_attribute_entries
from posthog.models.team import Team

from ..facade.contracts import InteractionSignature, SignatureExtractionInput

# Text that is data rather than a label: only digits and punctuation, an email, a UUID, a long hex id, or an
# element id a UI library generated per render. Such text splits one element into many signatures and can
# identify a person.
DATA_LIKE_TEXT_PATTERN = (
    r"(?i)(^[\d\s.,:;%$€£+\-/()]+$|[^@\s]+@[^@\s]+\.[a-z]{2,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}|[0-9a-f]{16,}"
    r"|^:r[0-9a-z]+:$|^(base-ui|radix|headlessui|mui|react-select|react-aria)-)"
)
# A numeric or UUID path segment is an object id, whatever the team's own path cleaning rules say.
ID_SEGMENT_PATTERN = r"/(\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(/|$)"
# Tags whose click is the action itself. `form` is left out because a click inside a form is rarely "the form".
CLICK_TARGET_TAGS_PATTERN = r"(?:^|;)(a|button|input|select|textarea|label)(?:\.|:|;|$)"
CLICK_TARGET_ELEMENT_PATTERN = r"^(?:a|button|input|select|textarea|label)(?:\.|:|$)"
INNERMOST_TAG_PATTERN = r"^([a-zA-Z0-9\-]+)"
# Landmark roles that say what kind of container an element sits in when nothing names the container.
ANCESTOR_ROLES = {
    "dialog": "a dialog",
    "alertdialog": "a dialog",
    "menu": "a menu",
    "navigation": "the navigation",
    "tablist": "a tab list",
    "toolbar": "a toolbar",
}
LABEL_MAX_LENGTH = 120
# One identifier and link target that carry this many labels show data or state, such as the current date range
# or a dashboard's name, so the label says nothing about which control it is.
VALUE_LABEL_MIN_DISTINCT = 3
# A value changes while the page stays the same, so at least one page shows this many of the control's labels.
VALUE_LABEL_MIN_ON_ONE_PAGE = 2
HREF_MAX_LENGTH = 200
_ATTRIBUTE_NAME_CHARS = r"[a-zA-Z0-9_:.\-]"

# The inner query splits each chain once into the control (`scope`) and what it sits in (`ancestors`), so the
# outer query's extracts read one string each instead of re-scanning the chain with depth-limited patterns.
# The sample chain is the most common one, so the classes the renderer falls back on describe the element most
# people clicked rather than whichever row ClickHouse read first.
SIGNATURE_QUERY = """
SELECT
    {path} AS path,
    event_type,
    {target_tag} AS target_tag,
    {label} AS label,
    {data_attr} AS data_attr,
    {ancestor} AS ancestor,
    {href} AS href,
    count() AS clicks,
    uniq(person_id) AS people,
    min(timestamp) AS first_seen,
    max(timestamp) AS last_seen,
    topK(1)(elements_chain)[1] AS sample_chain,
    any(current_url) AS sample_url
FROM (
    SELECT
        elements_chain,
        elements_chain_texts,
        elements_chain_href,
        person_id,
        timestamp,
        ifNull(properties.$pathname, '') AS pathname,
        ifNull(properties.$event_type, '') AS event_type,
        ifNull(properties.$current_url, '') AS current_url,
        {scope} AS scope,
        {ancestors} AS ancestors
    FROM events
    WHERE event = '$autocapture'
        AND timestamp >= {date_from}
        AND timestamp < {date_to}
        AND elements_chain != ''
)
GROUP BY path, event_type, target_tag, label, data_attr, ancestor, href
HAVING clicks >= {min_clicks}
ORDER BY clicks DESC
LIMIT {limit}
"""


def path_expr(team: Team) -> ast.Expr:
    cleaned = apply_path_cleaning(ast.Field(chain=["pathname"]), team)
    return parse_expr(
        "replaceRegexpAll({cleaned}, {id_segment}, {replacement})",
        {
            "cleaned": cleaned,
            "id_segment": ast.Constant(value=ID_SEGMENT_PATTERN),
            "replacement": ast.Constant(value=r"/:id\2"),
        },
    )


def target_tag_expr() -> ast.Expr:
    # `extract` returns the first match, and the chain is innermost first, so this is the nearest click target.
    return parse_expr(
        "coalesce(nullIf(extract(elements_chain, {targets}), ''), extract(elements_chain, {innermost}))",
        {
            "targets": ast.Constant(value=CLICK_TARGET_TAGS_PATTERN),
            "innermost": ast.Constant(value=INNERMOST_TAG_PATTERN),
        },
    )


def _scope_end_expr(depth: int) -> ast.Expr:
    # An icon's button can sit five elements up, so the control reaches at least to the nearest click target.
    return parse_expr(
        "greatest(arrayFirstIndex(x -> match(x, {click_target}), splitByChar(';', elements_chain)), {depth})",
        {"click_target": ast.Constant(value=CLICK_TARGET_ELEMENT_PATTERN), "depth": ast.Constant(value=depth)},
    )


def scope_expr(depth: int) -> ast.Expr:
    """The clicked element and its ancestors up to the click target, or up to `depth` when that is further."""
    return parse_expr(
        "arrayStringConcat(arraySlice(splitByChar(';', elements_chain), 1, {end}), ';')",
        {"end": _scope_end_expr(depth)},
    )


def ancestors_expr(depth: int) -> ast.Expr:
    """Everything above the control, innermost first."""
    return parse_expr(
        "arrayStringConcat(arraySlice(splitByChar(';', elements_chain), {end} + 1), ';')",
        {"end": _scope_end_expr(depth)},
    )


def _attribute_pattern(entry: str) -> str:
    name = re.escape(entry).replace(r"\*", f"{_ATTRIBUTE_NAME_CHARS}*")
    return rf'attr__{name}="([^"]*)"'


def _attribute_expr(source: str, entry: str) -> ast.Expr:
    # `extract` returns the first match, and both strings are innermost first, so the nearest element wins.
    return parse_expr(
        "nullIf(extract({source}, {pattern}), '')",
        {"source": ast.Field(chain=[source]), "pattern": ast.Constant(value=_attribute_pattern(entry))},
    )


# Icon buttons carry no text, so the accessible name is the next best label, then the tooltip. Inputs and
# forms carry none of those either; their placeholder, name or id is what tells two of them on one page apart.
LABEL_FALLBACK_ATTRIBUTES = ("aria-label", "title", "placeholder", "name", "id")
# The text of a form control is what the person typed into it, never a label for the control.
FORM_CONTROL_TAGS = ("input", "textarea", "select")


def _text_label_expr() -> ast.Expr:
    return parse_expr(
        "if({target_tag} IN {form_controls}, NULL, nullIf(elements_chain_texts[1], ''))",
        {
            "target_tag": target_tag_expr(),
            "form_controls": ast.Tuple(exprs=[ast.Constant(value=tag) for tag in FORM_CONTROL_TAGS]),
        },
    )


def _trimmed_expr(candidates: list[ast.Expr]) -> ast.Expr:
    candidate = ast.Call(name="coalesce", args=[*candidates, ast.Constant(value="")])
    return parse_expr(
        "substring(trim({candidate}), 1, {max_length})",
        {"candidate": candidate, "max_length": ast.Constant(value=LABEL_MAX_LENGTH)},
    )


def _blank_if_data_like(build: Callable[[], ast.Expr]) -> ast.Expr:
    # The same expression is built twice because one AST node cannot sit in two places of the tree.
    return parse_expr(
        "if(match({value}, {data_like}), '', {value_again})",
        {"value": build(), "value_again": build(), "data_like": ast.Constant(value=DATA_LIKE_TEXT_PATTERN)},
    )


def label_expr() -> ast.Expr:
    return _blank_if_data_like(
        lambda: _trimmed_expr(
            [_text_label_expr(), *(_attribute_expr("scope", attribute) for attribute in LABEL_FALLBACK_ATTRIBUTES)]
        )
    )


def data_attribute_expr(data_attributes: list[str]) -> ast.Expr:
    extracts = [_attribute_expr("scope", entry) for entry in wanted_attribute_entries(data_attributes)]
    if not extracts:
        return ast.Constant(value="")
    return ast.Call(name="coalesce", args=[*extracts, ast.Constant(value="")])


def _ancestor_role_expr() -> ast.Expr:
    branches: list[ast.Expr] = []
    for role, words in ANCESTOR_ROLES.items():
        branches.append(parse_expr("match(ancestors, {role})", {"role": ast.Constant(value=rf'attr__role="{role}"')}))
        branches.append(ast.Constant(value=words))
    return parse_expr(
        "nullIf({roles}, '')", {"roles": ast.Call(name="multiIf", args=[*branches, ast.Constant(value="")])}
    )


def ancestor_expr(data_attributes: list[str]) -> ast.Expr:
    """The nearest named thing the control sits in: a data attribute, else an accessible name, else a landmark role."""
    return _blank_if_data_like(
        lambda: _trimmed_expr(
            [
                *(_attribute_expr("ancestors", entry) for entry in wanted_attribute_entries(data_attributes)),
                _attribute_expr("ancestors", "aria-label"),
                _ancestor_role_expr(),
            ]
        )
    )


def href_expr(team: Team) -> ast.Expr:
    cleaned = apply_path_cleaning(ast.Field(chain=["elements_chain_href"]), team)
    return parse_expr(
        "substring(replaceRegexpOne({cleaned}, '[?#].*$', ''), 1, {max_length})",
        {"cleaned": cleaned, "max_length": ast.Constant(value=HREF_MAX_LENGTH)},
    )


def build_signature_query(team: Team, params: SignatureExtractionInput) -> ast.SelectQuery:
    data_attributes = team.data_attributes or []
    query = parse_select(
        SIGNATURE_QUERY,
        placeholders={
            "path": path_expr(team),
            "target_tag": target_tag_expr(),
            "label": label_expr(),
            "data_attr": data_attribute_expr(data_attributes),
            "ancestor": ancestor_expr(data_attributes),
            "href": href_expr(team),
            "scope": scope_expr(params.context_depth),
            "ancestors": ancestors_expr(params.context_depth),
            "date_from": ast.Constant(value=params.date_from),
            "date_to": ast.Constant(value=params.date_to),
            "min_clicks": ast.Constant(value=params.min_clicks),
            "limit": ast.Constant(value=params.limit),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    return query


def extract_signatures(team: Team, params: SignatureExtractionInput) -> list[InteractionSignature]:
    response = execute_hogql_query(
        query=build_signature_query(team, params),
        team=team,
        query_type="semantic_autocapture_signatures",
        workload=Workload.OFFLINE,
    )
    columns = response.columns or []
    return merge_value_labels([InteractionSignature(**dict(zip(columns, row))) for row in response.results or []])


@frozen
class _IdentifiedControl:
    """One control across pages: its identifier and its link target."""

    identifier: str
    href: str


def _identified_control(signature: InteractionSignature) -> _IdentifiedControl:
    return _IdentifiedControl(identifier=signature.data_attr, href=signature.href)


def value_label_controls(signatures: list[InteractionSignature]) -> set[_IdentifiedControl]:
    """Identifier and link target pairs whose labels vary, so the label is a value rather than a name."""
    # A shared identifier, such as a row's "more" button, can carry a fixed accessible name that differs from page
    # to page, and the same name can come in different letter case. Neither makes the label a value, so labels are
    # compared without case and one page must show more than one of them.
    labels: defaultdict[_IdentifiedControl, defaultdict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for signature in signatures:
        if signature.data_attr and signature.label:
            labels[_identified_control(signature)][signature.path].add(signature.label.casefold())
    return {
        control
        for control, pages in labels.items()
        if len(set().union(*pages.values())) >= VALUE_LABEL_MIN_DISTINCT
        and any(len(seen) >= VALUE_LABEL_MIN_ON_ONE_PAGE for seen in pages.values())
    }


def merge_value_labels(signatures: list[InteractionSignature]) -> list[InteractionSignature]:
    """Signatures that differ only by a value label merged into one, keeping the most clicked label as an example."""
    controls = value_label_controls(signatures)
    if not controls:
        return signatures
    # One example per control on every page, so the same control reads the same wherever it appears.
    example: dict[_IdentifiedControl, InteractionSignature] = {}
    for signature in signatures:
        control = _identified_control(signature)
        if control not in controls:
            continue
        best = example.get(control)
        if best is None or signature.clicks > best.clicks:
            example[control] = signature
    merged: dict[tuple[str, ...], InteractionSignature] = {}
    kept: list[InteractionSignature] = []
    for signature in signatures:
        if _identified_control(signature) not in controls:
            kept.append(signature)
            continue
        key = (
            signature.path,
            signature.event_type,
            signature.target_tag,
            signature.data_attr,
            signature.ancestor,
            signature.href,
        )
        label = example[_identified_control(signature)].label
        current = merged.get(key)
        if current is None:
            merged[key] = replace(signature, label=label, label_is_value=True)
            continue
        top = current if current.clicks >= signature.clicks else signature
        merged[key] = replace(
            top,
            label=label,
            label_is_value=True,
            clicks=current.clicks + signature.clicks,
            # People can overlap between the merged rows, so the larger count is a lower bound.
            people=max(current.people, signature.people),
            first_seen=min(current.first_seen, signature.first_seen),
            last_seen=max(current.last_seen, signature.last_seen),
        )
    return sorted([*kept, *merged.values()], key=lambda signature: -signature.clicks)
