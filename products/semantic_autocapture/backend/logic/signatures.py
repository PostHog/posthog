"""
Distinct interaction signatures from `$autocapture` events.

A signature is the stable part of an element chain plus the page it was clicked on. Thousands of clicks
on one button collapse into one row, so the later embedding, clustering and labeling steps run per element.
"""

from __future__ import annotations

import re

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import apply_path_cleaning
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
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
INNERMOST_TAG_PATTERN = r"^([a-zA-Z0-9\-]+)"
LABEL_MAX_LENGTH = 120
HREF_MAX_LENGTH = 200
_ATTRIBUTE_NAME_CHARS = r"[a-zA-Z0-9_:.\-]"

SIGNATURE_QUERY = """
SELECT
    {path} AS path,
    ifNull(properties.$event_type, '') AS event_type,
    {target_tag} AS target_tag,
    {label} AS label,
    {data_attr} AS data_attr,
    {href} AS href,
    count() AS clicks,
    uniq(person_id) AS people,
    min(timestamp) AS first_seen,
    max(timestamp) AS last_seen,
    any(elements_chain) AS sample_chain,
    any(ifNull(properties.$current_url, '')) AS sample_url
FROM events
WHERE event = '$autocapture'
    AND timestamp >= {date_from}
    AND timestamp < {date_to}
    AND elements_chain != ''
GROUP BY path, event_type, target_tag, label, data_attr, href
HAVING clicks >= {min_clicks}
ORDER BY clicks DESC
LIMIT {limit}
"""


def path_expr(team: Team) -> ast.Expr:
    cleaned = apply_path_cleaning(parse_expr("properties.$pathname"), team)
    return parse_expr(
        "replaceRegexpAll(ifNull({cleaned}, ''), {id_segment}, {replacement})",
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


def _scoped_attribute_pattern(entry: str, depth: int) -> str:
    name = re.escape(entry).replace(r"\*", f"{_ATTRIBUTE_NAME_CHARS}*")
    # The lazy `{0,n}?` tries the clicked element first, then each ancestor in turn, so the nearest wins.
    return rf'^(?:[^;]*;){{0,{max(depth - 1, 0)}}}?[^;]*attr__{name}="([^"]*)"'


def _scoped_attribute_expr(entry: str, depth: int) -> ast.Expr:
    return parse_expr(
        "nullIf(extract(elements_chain, {pattern}), '')",
        {"pattern": ast.Constant(value=_scoped_attribute_pattern(entry, depth))},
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


def _raw_label_expr(depth: int) -> ast.Expr:
    fallbacks = [_scoped_attribute_expr(attribute, depth) for attribute in LABEL_FALLBACK_ATTRIBUTES]
    candidate = ast.Call(name="coalesce", args=[_text_label_expr(), *fallbacks, ast.Constant(value="")])
    return parse_expr(
        "substring(trim({candidate}), 1, {max_length})",
        {"candidate": candidate, "max_length": ast.Constant(value=LABEL_MAX_LENGTH)},
    )


def label_expr(depth: int) -> ast.Expr:
    return parse_expr(
        "if(match({label}, {data_like}), '', {label_again})",
        {
            "label": _raw_label_expr(depth),
            "label_again": _raw_label_expr(depth),
            "data_like": ast.Constant(value=DATA_LIKE_TEXT_PATTERN),
        },
    )


def data_attribute_expr(data_attributes: list[str], depth: int) -> ast.Expr:
    extracts = [_scoped_attribute_expr(entry, depth) for entry in wanted_attribute_entries(data_attributes)]
    if not extracts:
        return ast.Constant(value="")
    return ast.Call(name="coalesce", args=[*extracts, ast.Constant(value="")])


def href_expr(team: Team) -> ast.Expr:
    cleaned = apply_path_cleaning(ast.Field(chain=["elements_chain_href"]), team)
    return parse_expr(
        "substring(replaceRegexpOne({cleaned}, '[?#].*$', ''), 1, {max_length})",
        {"cleaned": cleaned, "max_length": ast.Constant(value=HREF_MAX_LENGTH)},
    )


def build_signature_query(team: Team, params: SignatureExtractionInput) -> ast.SelectQuery:
    query = parse_select(
        SIGNATURE_QUERY,
        placeholders={
            "path": path_expr(team),
            "target_tag": target_tag_expr(),
            "label": label_expr(depth=params.context_depth),
            "data_attr": data_attribute_expr(team.data_attributes or [], depth=params.context_depth),
            "href": href_expr(team),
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
    return [InteractionSignature(**dict(zip(columns, row))) for row in response.results or []]
