from collections.abc import Sequence
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from typing import Any, Union, get_args, get_origin

import pytz

from posthog.hogql import ast
from posthog.hogql.ast import AST, AST_CLASSES, Constant, Expr, HogQLXAttribute, HogQLXTag

_LIKE_ANY = object()  # '%' token: matches any run of characters, including empty
_LIKE_ONE = object()  # '_' token: matches exactly one character

# One read each week, from the current time back to 52 weeks before it.
_OFFSET_READS_IN_PAST_YEAR = 53


def like_matches(pattern: str, text: str) -> bool:
    """
    Python implementation of ClickHouse LIKE pattern matching (case-sensitive).
    See https://github.com/ClickHouse/ClickHouse/blob/master/src/Functions/MatchImpl.h

    LIKE is case-sensitive matching where:
    - % matches any sequence of characters (including empty)
    - _ matches exactly one character
    - \\ escapes the next character (\\%, \\_, \\\\)
    - Other characters match literally (case-sensitive)

    Uses a greedy linear-scan matcher (O(len(pattern) * len(text))) rather than a
    translated regex: a regex with one `.*` per `%` backtracks super-linearly, so a
    pattern of many `%` against a short text pins a CPU for minutes (ReDoS, CWE-1333).
    """
    tokens: list[object] = []
    i = 0
    n = len(pattern)
    while i < n:
        char = pattern[i]
        if char == "%":
            tokens.append(_LIKE_ANY)
        elif char == "_":
            tokens.append(_LIKE_ONE)
        elif char == "\\" and i + 1 < n:
            i += 1
            tokens.append(pattern[i])
        else:
            tokens.append(char)
        i += 1

    # Greedy two-pointer wildcard match: advance through text and tokens together, and
    # on a mismatch fall back to the most recent `%`, letting it consume one more char.
    t = 0
    p = 0
    star_p = -1
    star_t = 0
    tlen = len(text)
    plen = len(tokens)
    while t < tlen:
        if p < plen and (tokens[p] is _LIKE_ONE or tokens[p] == text[t]):
            t += 1
            p += 1
        elif p < plen and tokens[p] is _LIKE_ANY:
            star_p = p
            star_t = t
            p += 1
        elif star_p != -1:
            p = star_p + 1
            star_t += 1
            t = star_t
        else:
            return False
    while p < plen and tokens[p] is _LIKE_ANY:
        p += 1
    return p == plen


def ilike_matches(pattern: str, text: str) -> bool:
    # ilike is like like, but unlike like, ilike is, like, case-insensitive
    return like_matches(pattern.lower(), text.lower())


def is_json_verbatim(value: str) -> bool:
    """True when JSON text stores the string unchanged: non-empty printable ASCII with no quote or backslash."""
    return bool(value) and all(" " <= char <= "~" and char not in '"\\' for char in value)


def unwrap_optional(t):
    if get_origin(t) is Union and type(None) in get_args(t):
        # Return the first argument, which is the actual type in Optional[type]
        return next(arg for arg in get_args(t) if arg is not type(None))
    return t


def unwrap_list(t):
    if get_origin(t) is list and len(get_args(t)) == 1:
        return get_args(t)[0]
    return t


def is_ast_subclass(t):
    return isinstance(t, type) and issubclass(t, AST)


def is_simple_value(value: Any) -> bool:
    if isinstance(value, int) or isinstance(value, float) or isinstance(value, str) or isinstance(value, bool):
        return True
    if isinstance(value, list):
        return all(is_simple_value(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and is_simple_value(val) for key, val in value.items())
    return False


def deserialize_hx_tag(hog_tag: dict) -> HogQLXTag:
    tag_kind = hog_tag.get("__hx_tag", None)
    if tag_kind is None:
        raise ValueError("Missing '__hx_tag' key in HogQLXTag")

    attributes = []
    for k, v in hog_tag.items():
        if k == "__hx_tag":
            continue
        value: Any
        if isinstance(v, list):
            value = [
                deserialize_hx_ast(item)
                if isinstance(item, dict) and ("__hx_tag" in item or "__hx_ast" in item)
                else item
                for item in v
            ]
        else:
            value = deserialize_hx_ast(v) if isinstance(v, dict) and ("__hx_tag" in v or "__hx_ast" in v) else v
        attributes.append(HogQLXAttribute(name=k, value=value))

    return HogQLXTag(kind=tag_kind, attributes=attributes)


def deserialize_hx_ast(hog_ast: dict) -> AST:
    """
    Deserialize a HX AST and tag dicts into real Python AST classes.
      - Dicts with `__hx_ast` -> AST node
      - Dicts with `__hx_tag` -> HogQLXTag
      - Lists that may contain tags, primitive values, or more lists
    """
    tag_kind = hog_ast.get("__hx_tag")
    if tag_kind is not None:
        return deserialize_hx_tag(hog_ast)

    kind = hog_ast.get("__hx_ast")
    if kind is None or kind not in AST_CLASSES:
        raise ValueError(f"Invalid or missing '__hx_ast' kind: {kind}")

    cls = AST_CLASSES[kind]
    cls_fields = {f.name: f.type for f in fields(cls)}
    init_args: dict[str, Any] = {}

    def _deserialize(value: Any, field_type: Any) -> Any:
        if isinstance(value, dict) and "__hx_tag" in value:
            return deserialize_hx_tag(value)

        if isinstance(value, dict) and "__hx_ast" in value:
            return deserialize_hx_ast(value)

        if isinstance(value, list):
            elem_type = unwrap_list(field_type)
            return [_deserialize(v, elem_type) for v in value]

        if is_ast_subclass(field_type):
            if (field_type in (Expr, Constant)) and is_simple_value(value):
                return Constant(value=value)
            raise ValueError(f"Invalid type for field expecting '{field_type.__name__}', got '{type(value).__name__}'")

        if is_simple_value(value):
            return value

        raise ValueError(f"Unexpected value of type '{type(value).__name__}' for field expecting '{field_type}'")

    for key, value in hog_ast.items():
        if key == "__hx_ast":
            continue
        if key not in cls_fields:
            raise ValueError(f"Unexpected field '{key}' for AST node '{kind}'")

        init_args[key] = _deserialize(value, cls_fields[key])

    return cls(**init_args)


def map_virtual_properties(e: ast.Expr):
    if (
        isinstance(e, ast.Field)
        and len(e.chain) >= 2
        and e.chain[-2] == "properties"
        and isinstance(e.chain[-1], str)
        and e.chain[-1].startswith("$virt")
    ):
        # we pretend virtual properties are regular properties, but they should map to the same field directly on the parent table
        return ast.Field(chain=[*e.chain[:-2], e.chain[-1]])
    return e


def alias_output_columns(query: ast.SelectQuery | ast.SelectSetQuery, names: Sequence[str]) -> bool:
    """Give each output column of ``query`` an explicit alias from ``names``, in order.

    HogQL names some output columns differently from the engine that runs the printed SQL, and keeps
    one column per name when a query reads another by name. A caller that re-selects the output pins
    the names the engine gives it. Only the first branch of a union names the output. An item that
    already outputs its name is kept as it is, because re-aliasing a bare reference to an array join
    or select alias would define that alias a second time.

    A star expands to an unknown number of columns, so a select list holding one, or one whose length
    differs from ``names``, is left unchanged and the call returns False. On a resolved query the alias
    types and the columns the select and every enclosing union export follow the new names.
    """
    union_types: list[ast.SelectSetQueryType] = []
    select = query
    while isinstance(select, ast.SelectSetQuery):
        if isinstance(select.type, ast.SelectSetQueryType):
            union_types.append(select.type)
        select = select.initial_select_query
    if len(select.select) != len(names) or any(
        isinstance(item, ast.ColumnsExpr) or (isinstance(item, ast.Field) and item.chain[-1] == "*")
        for item in select.select
    ):
        return False

    select_type = select.type if isinstance(select.type, ast.SelectQueryType) else None
    columns: dict[str, ast.Type] = {}
    aliased: list[ast.Expr] = []
    for item, name in zip(select.select, names):
        if (isinstance(item, ast.Alias) and item.alias == name and not item.hidden) or (
            isinstance(item, ast.Field) and item.chain == [name]
        ):
            aliased.append(item)
            if select_type is not None:
                columns[name] = item.type or ast.UnknownType()
            continue
        expr = item.expr if isinstance(item, ast.Alias) else item
        if select_type is None:
            aliased.append(ast.Alias(alias=name, expr=expr))
            continue
        item_type = item.type.type if isinstance(item.type, ast.FieldAliasType) else item.type
        alias_type = ast.FieldAliasType(alias=name, type=item_type or ast.UnknownType())
        aliased.append(ast.Alias(alias=name, expr=expr, type=alias_type))
        columns[name] = alias_type
    select.select = aliased
    if select_type is not None:
        select_type.columns = columns
        for union_type in union_types:
            union_type.columns = columns
    return True


def is_integer_timezone(timezone: str) -> bool:
    # Callers store values in UTC hour buckets. Those buckets add up into local hours and days only while the
    # UTC offset is a whole number of hours. The offset at the current time does not prove that for a full
    # query range: Australia/Lord_Howe is UTC+10:30 in standard time and UTC+11 in daylight time.
    # The past year contains every offset of a zone that changes with the seasons, so the check reads one
    # offset for each week of it. A daylight time period lasts for months, so none falls between two reads.
    try:
        parsed = pytz.timezone(timezone)
    except pytz.UnknownTimeZoneError:
        return False
    now = datetime.now(UTC)
    for weeks_ago in range(_OFFSET_READS_IN_PAST_YEAR):
        # An aware datetime avoids pytz raising on a naive time in a DST transition hour.
        offset = (now - timedelta(weeks=weeks_ago)).astimezone(parsed).utcoffset()
        assert offset is not None
        if offset.total_seconds() % 3600 != 0:
            return False
    return True
