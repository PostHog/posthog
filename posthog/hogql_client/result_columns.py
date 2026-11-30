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

_FAMILIES_JSON_HOLDS = frozenset({"string", "fixed_string", "enum", "boolean", "json"})
_FAMILIES_OF_TEXT_KEYS = frozenset({"string", "fixed_string", "enum"})
_WIDEST_INTEGER_JSON_HOLDS = 64


def to_wire(rows: list, types: list) -> list:
    columns = list(zip(*rows, strict=True)) if rows else [() for _ in types]
    if len(columns) != len(types):
        raise ValueError(f"Rows of {len(columns)} columns with {len(types)} column types have no wire form")
    return [_converted(values, _both_ways(column_type)[0]) for values, (_, column_type) in zip(columns, types)]


def from_wire(columns: list, types: list) -> list[tuple]:
    read = [
        _converted(values, _both_ways(column_type)[1]) for values, (_, column_type) in zip(columns, types, strict=True)
    ]
    return list(zip(*read, strict=True))


def _converted(values: Iterable, convert: _Convert | None) -> Iterable:
    return values if convert is None else list(map(convert, values))


def _both_ways(column_type: str) -> _BothWays:
    return _both_ways_for(parse_clickhouse_type(column_type))


def _both_ways_for(column_type: RuntimeType) -> _BothWays:
    to_wire_value, from_wire_value = _both_ways_for_present_values(column_type)
    if not column_type.nullable:
        return to_wire_value, from_wire_value
    return _keeping_null(to_wire_value), _keeping_null(from_wire_value)


def _keeping_null(convert: _Convert | None) -> _Convert | None:
    if convert is None:
        return None
    return lambda value: None if value is None else convert(value)


def _both_ways_for_present_values(column_type: RuntimeType) -> _BothWays:
    match column_type.family:
        case family if family in _FAMILIES_JSON_HOLDS:
            return None, None
        case "integer":
            return (None, None) if (column_type.bits or 0) <= _WIDEST_INTEGER_JSON_HOLDS else (str, int)
        case "float":
            return _float_to_wire, float
        case "decimal":
            return str, Decimal
        case "date":
            return None, date.fromisoformat
        case "datetime":
            return None, _datetime_from_wire(column_type.timezone)
        case "uuid":
            return None, UUID
        case "array" if column_type.item_type is not None:
            return _array_both_ways(column_type.item_type)
        case "tuple":
            return _tuple_both_ways(column_type.item_types)
        case "map" if column_type.key_type is not None and column_type.value_type is not None:
            return _map_both_ways(column_type.key_type, column_type.value_type)
        case _:
            return _refusing_what_json_would_change(column_type.source or column_type.family), None


def _float_to_wire(value: float) -> float | str:
    return value if math.isfinite(value) else repr(value)


def _datetime_from_wire(timezone_name: str | None) -> _Convert:
    if timezone_name is None:
        return datetime.fromisoformat
    timezone = pytz.timezone(timezone_name)
    return lambda value: datetime.fromisoformat(value).astimezone(timezone)


def _array_both_ways(item_type: RuntimeType) -> _BothWays:
    item_to_wire, item_from_wire = _both_ways_for(item_type)
    return _for_each_item(item_to_wire), _for_each_item(item_from_wire)


def _for_each_item(convert: _Convert | None) -> _Convert | None:
    if convert is None:
        return None
    return lambda values: list(map(convert, values))


def _tuple_both_ways(item_types: tuple[RuntimeType, ...]) -> _BothWays:
    each_way = [_both_ways_for(item_type) for item_type in item_types]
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


def _map_both_ways(key_type: RuntimeType, value_type: RuntimeType) -> _BothWays:
    key_to_wire, key_from_wire = _both_ways_for(key_type)
    value_to_wire, value_from_wire = _both_ways_for(value_type)
    if key_type.family in _FAMILIES_OF_TEXT_KEYS:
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
