from collections.abc import Sequence
from dataclasses import MISSING, fields
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cache
from types import NoneType, UnionType
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

import pytz

from posthog.hogql import ast
from posthog.hogql.ast import AST, AST_CLASSES, Constant, Expr, HogQLXAttribute, HogQLXTag
from posthog.hogql.base import Type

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


_NO_MATCH = object()


@cache
def _field_types(kind: str) -> dict[str, Any]:
    cls = AST_CLASSES[kind]
    hints = get_type_hints(cls)
    return {field.name: hints[field.name] for field in fields(cls) if field.init}


@cache
def _required_fields(kind: str) -> tuple[str, ...]:
    return tuple(
        field.name
        for field in fields(AST_CLASSES[kind])
        if field.init and field.default is MISSING and field.default_factory is MISSING
    )


def _match_field_type(value: Any, expected: Any, where: str) -> Any:
    """Return `value` as the type `expected`, or `_NO_MATCH`. Raises only when a value nested inside it is invalid."""
    if expected is Any:
        if isinstance(value, list):
            return [_as_field_value(item, Any, where) for item in value]
        return value if value is None or isinstance(value, AST) or is_simple_value(value) else _NO_MATCH
    if expected is NoneType:
        return None if value is None else _NO_MATCH

    origin = get_origin(expected)
    if origin is list:
        if not isinstance(value, list):
            return _NO_MATCH
        (item_type,) = get_args(expected)
        return [_as_field_value(item, item_type, where) for item in value]
    if origin is tuple:
        item_types = get_args(expected)
        if not isinstance(value, list | tuple) or len(value) != len(item_types):
            return _NO_MATCH
        return tuple(_as_field_value(item, item_type, where) for item, item_type in zip(value, item_types))
    if origin is dict:
        if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
            return _NO_MATCH
        _, item_type = get_args(expected)
        return {key: _as_field_value(item, item_type, where) for key, item in value.items()}
    if origin is Literal:
        return value if isinstance(value, str) and value in get_args(expected) else _NO_MATCH

    if not isinstance(expected, type):
        return _NO_MATCH
    if issubclass(expected, AST):
        if isinstance(value, expected):
            return value
        # A plain value where an expression is declared becomes a constant. A Hog value that is inserted into
        # `sql(...)` with `{...}` arrives this way.
        if expected in (Expr, Constant) and not isinstance(value, AST) and is_simple_value(value):
            return Constant(value=value)
        return _NO_MATCH
    if issubclass(expected, StrEnum):
        return expected(value) if isinstance(value, str) and value in set(expected) else _NO_MATCH
    if expected is bool:
        return value if isinstance(value, bool) else _NO_MATCH
    if expected is int:
        return value if isinstance(value, int) and not isinstance(value, bool) else _NO_MATCH
    if expected is str:
        return value if isinstance(value, str) else _NO_MATCH
    return _NO_MATCH


def _as_field_value(value: Any, expected: Any, where: str) -> Any:
    # The parser only builds nodes whose fields hold the declared types, and the passes that run after it, such as
    # the resolver and the SQL printer, rely on that without checking. This dict was built by a user's Hog code,
    # so a value that does not fit the declared type of its field is refused here.
    if isinstance(value, dict) and ("__hx_ast" in value or "__hx_tag" in value):
        value = deserialize_hx_ast(value)

    options = get_args(expected) if get_origin(expected) in (Union, UnionType) else (expected,)
    for option in options:
        matched = _match_field_type(value, option, where)
        if matched is not _NO_MATCH:
            return matched
    raise ValueError(f"Invalid value of type '{type(value).__name__}' for '{where}'")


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
    cls = AST_CLASSES.get(kind) if isinstance(kind, str) else None
    # A `Type` node records what the resolver worked out for an expression, such as the table or column it refers
    # to. Later passes take it as that result, so a dict from Hog code must not be able to build one.
    if cls is None or issubclass(cls, Type):
        raise ValueError(f"Invalid or missing '__hx_ast' kind: {kind}")

    field_types = _field_types(kind)
    init_args: dict[str, Any] = {}

    for key, value in hog_ast.items():
        if key == "__hx_ast":
            continue
        if key not in field_types:
            raise ValueError(f"Unexpected field '{key}' for AST node '{kind}'")

        init_args[key] = _as_field_value(value, field_types[key], f"{kind}.{key}")

    # The Hog compiler leaves a field out of the dict when its value is None, so a missing field is read as None
    # and checked against the declared type like any other value.
    for key in _required_fields(kind):
        if key not in init_args:
            init_args[key] = _as_field_value(None, field_types[key], f"{kind}.{key}")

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
