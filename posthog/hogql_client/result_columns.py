import math
from collections.abc import Callable, Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytz

from posthog.hogql.type_system import RuntimeType, parse_clickhouse_type

type _Convert = Callable[[Any], Any]
type _BothWays = tuple[_Convert | None, _Convert | None]

_TEXT_FAMILIES = frozenset({"string", "fixed_string", "enum"})
_WIDEST_INTEGER_JSON_HOLDS = 64


def to_wire(rows: list, types: list, *, text_may_be_bytes: bool) -> list:
    columns = list(zip(*rows, strict=True)) if rows else [() for _ in types]
    if len(columns) != len(types):
        raise ValueError(f"Rows of {len(columns)} columns with {len(types)} column types have no wire form")
    text = _text_both_ways(text_may_be_bytes)
    return [_converted(values, _both_ways(column_type, text)[0]) for values, (_, column_type) in zip(columns, types)]


def from_wire(columns: list, types: list, *, text_may_be_bytes: bool) -> list[tuple]:
    text = _text_both_ways(text_may_be_bytes)
    read = [
        _converted(values, _both_ways(column_type, text)[1])
        for values, (_, column_type) in zip(columns, types, strict=True)
    ]
    return list(zip(*read, strict=True))


def _converted(values: Iterable, convert: _Convert | None) -> Iterable:
    return values if convert is None else list(map(convert, values))


def _text_both_ways(text_may_be_bytes: bool) -> _BothWays:
    return (_text_to_wire, _text_from_wire) if text_may_be_bytes else (None, None)


def _text_to_wire(value: str | bytes) -> str | dict[str, str]:
    return {"hex": value.hex()} if isinstance(value, bytes) else value


def _text_from_wire(value: str | dict[str, str]) -> str | bytes:
    return bytes.fromhex(value["hex"]) if isinstance(value, dict) else value


def _both_ways(column_type: str, text: _BothWays) -> _BothWays:
    return _both_ways_for(parse_clickhouse_type(column_type), text)


def _both_ways_for(column_type: RuntimeType, text: _BothWays) -> _BothWays:
    to_wire_value, from_wire_value = _both_ways_for_present_values(column_type, text)
    if not column_type.nullable:
        return to_wire_value, from_wire_value
    return _keeping_null(to_wire_value), _keeping_null(from_wire_value)


def _keeping_null(convert: _Convert | None) -> _Convert | None:
    if convert is None:
        return None
    return lambda value: None if value is None else convert(value)


def _both_ways_for_present_values(column_type: RuntimeType, text: _BothWays) -> _BothWays:
    if column_type.family in _TEXT_FAMILIES:
        return text
    if column_type.family in _BOTH_WAYS_BY_FAMILY:
        return _BOTH_WAYS_BY_FAMILY[column_type.family]
    match column_type.family:
        case "integer":
            return (None, None) if (column_type.bits or 0) <= _WIDEST_INTEGER_JSON_HOLDS else (str, int)
        case "datetime":
            return None, _datetime_from_wire(column_type.timezone)
        case "array" if column_type.item_type is not None:
            return _array_both_ways(column_type.item_type, text)
        case "tuple":
            return _tuple_both_ways(column_type.item_types, text)
        case "map" if column_type.key_type is not None and column_type.value_type is not None:
            return _map_both_ways(column_type.key_type, column_type.value_type, text)
        case "aggregate_state" if column_type.wrapped_type is not None:
            return _both_ways_for(column_type.wrapped_type, text)
        case _:
            return _refusing_what_json_would_change(column_type.source or column_type.family), None


def _float_to_wire(value: float) -> float | str:
    return value if math.isfinite(value) else repr(value)


_BOTH_WAYS_BY_FAMILY: dict[str, _BothWays] = {
    "boolean": (None, None),
    "json": (None, None),
    "float": (_float_to_wire, float),
    "decimal": (str, Decimal),
    "date": (None, date.fromisoformat),
    "uuid": (None, UUID),
}


def _datetime_from_wire(timezone_name: str | None) -> _Convert:
    if timezone_name is None:
        return datetime.fromisoformat
    timezone = pytz.timezone(timezone_name)
    return lambda value: datetime.fromisoformat(value).astimezone(timezone)


def _array_both_ways(item_type: RuntimeType, text: _BothWays) -> _BothWays:
    item_to_wire, item_from_wire = _both_ways_for(item_type, text)
    return _for_each_item(item_to_wire), _for_each_item(item_from_wire)


def _for_each_item(convert: _Convert | None) -> _Convert | None:
    if convert is None:
        return None
    return lambda values: list(map(convert, values))


def _tuple_both_ways(item_types: tuple[RuntimeType, ...], text: _BothWays) -> _BothWays:
    each_way = [_both_ways_for(item_type, text) for item_type in item_types]
    to_wire_items = [to_wire_value for to_wire_value, _ in each_way]
    from_wire_items = [from_wire_value for _, from_wire_value in each_way]
    return (
        None if not any(to_wire_items) else _item_by_item(to_wire_items, list),
        tuple if not any(from_wire_items) else _item_by_item(from_wire_items, tuple),
    )


def _item_by_item(converts: list[_Convert | None], collect: Callable[[Iterable], Any]) -> _Convert:
    return lambda values: collect(
        value if convert is None else convert(value) for convert, value in zip(converts, values, strict=True)
    )


def _map_both_ways(key_type: RuntimeType, value_type: RuntimeType, text: _BothWays) -> _BothWays:
    key_to_wire, key_from_wire = _both_ways_for(key_type, text)
    value_to_wire, value_from_wire = _both_ways_for(value_type, text)
    if key_type.family in _TEXT_FAMILIES:
        return _for_each_map_value(value_to_wire), _for_each_map_value(value_from_wire)
    pair_to_wire = _item_by_item([key_to_wire, value_to_wire], list)
    pair_from_wire = _item_by_item([key_from_wire, value_from_wire], tuple)
    return (
        lambda mapping: [pair_to_wire(pair) for pair in mapping.items()],
        lambda pairs: dict(map(pair_from_wire, pairs)),
    )


def _for_each_map_value(convert: _Convert | None) -> _Convert | None:
    if convert is None:
        return None
    return lambda mapping: {key: convert(value) for key, value in mapping.items()}


def _refusing_what_json_would_change(column_type: str) -> _Convert:
    def refuse_or_pass(value: Any) -> Any:
        if value is None or type(value) in (str, int, bool):
            return value
        raise TypeError(f"Cannot send a {type(value).__name__} in a column of type {column_type}")

    return refuse_or_pass
