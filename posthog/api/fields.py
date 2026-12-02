"""Reusable DRF serializer fields shared across the API.

Add generic, endpoint-agnostic serializer field types here so viewsets can
reuse them instead of redefining local copies.
"""

import json
from collections.abc import Mapping
from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.fields import empty


class OptionalBooleanField(serializers.BooleanField):
    """BooleanField that returns None when missing instead of False."""

    default_empty_html = None

    def __init__(self, **kwargs):
        kwargs.setdefault("allow_null", True)
        super().__init__(**kwargs)


class OmittableBooleanField(serializers.BooleanField):
    default_empty_html = empty


@extend_schema_field({"type": "string"})
class JSONStringFilterField(serializers.JSONField):
    """JSONField exposed as a JSON-encoded string in the schema (for query string clients)."""

    pass


class RepeatedOrCommaSeparatedListField(serializers.ListField):
    """ListField for query params that accepts values either as repeated keys
    (?ids=1&ids=2) or as a single comma-separated value (?ids=1,2). The latter is how our
    generated TS client (and plain URLSearchParams) serializes a number[] query param, so
    without this a caller using the generated client gets a validation error.
    """

    def get_value(self, dictionary: Any) -> Any:
        value = super().get_value(dictionary)
        if isinstance(value, list) and len(value) == 1 and isinstance(value[0], str) and "," in value[0]:
            return value[0].split(",")
        return value


class JSONTolerantListField(serializers.ListField):
    """ListField that also accepts a single JSON-encoded array as the query value.

    Standard clients send array query params as repeated params
    (?scopes=a&scopes=b), which DRF reads via ``getlist``. Some clients (e.g. the
    MCP client) send a single JSON-encoded array instead (?scopes=["a","b"]);
    accept that too so both encodings resolve to the same filter.
    """

    def get_value(self, dictionary):
        value = super().get_value(dictionary)
        if isinstance(value, list) and len(value) == 1 and isinstance(value[0], str):
            candidate = value[0].strip()
            if candidate.startswith("[") and candidate.endswith("]"):
                try:
                    parsed = json.loads(candidate)
                except (json.JSONDecodeError, ValueError):
                    return value
                if isinstance(parsed, list):
                    return parsed
        return value


@extend_schema_field(
    {
        "oneOf": [
            {"type": "string", "minLength": 1},
            {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1},
        ]
    }
)
class CoercedStringListField(serializers.Field):
    """A single string or a non-empty list of non-empty strings, normalized to ``list[str]``.

    Blank strings and non-string items are rejected. ``max_items`` bounds the list length.
    Override ``error_messages["invalid"]`` for an endpoint-specific message. Subclass with
    ``@extend_schema_field`` to add endpoint-specific schema bounds (e.g. ``maxItems``).
    """

    default_error_messages = {
        "invalid": "Provide a string or a non-empty list of non-empty strings.",
        "max_items": "Ensure this field has no more than {max_items} elements.",
    }

    def __init__(self, *, max_items: int | None = None, **kwargs: Any) -> None:
        self.max_items = max_items
        super().__init__(**kwargs)

    def to_representation(self, value: Any) -> Any:
        return value

    def to_internal_value(self, data: Any) -> list[str]:
        items = [data] if isinstance(data, str) else data
        if not isinstance(items, list) or not items or not all(isinstance(item, str) and item for item in items):
            self.fail("invalid")
        if self.max_items is not None and len(items) > self.max_items:
            self.fail("max_items", max_items=self.max_items)
        return items


class LengthFirstListField(serializers.ListField):
    # DRF checks max_length only after it validates every item, so an oversized list of bad items
    # builds one error per item before it fails. Check the length first to reject it in constant time.
    def to_internal_value(self, data: Any) -> list[Any]:
        if self.max_length is not None and isinstance(data, list) and len(data) > self.max_length:
            self.fail("max_length", max_length=self.max_length)
        return super().to_internal_value(data)


MAX_LISTED_REFUSALS = 20


def refused_items_message(name: str, reasons: Mapping[int, str]) -> str:
    """One message for a refused batch, such as `descriptions[2]: ...`, keyed by the position of each refused item.

    The API error response carries only the first error it finds, so an agent would learn about one bad item per call.
    """
    listed = [f"{name}[{index}]: {reason}" for index, reason in sorted(reasons.items())[:MAX_LISTED_REFUSALS]]
    if len(reasons) > MAX_LISTED_REFUSALS:
        listed.append(f"{len(reasons) - MAX_LISTED_REFUSALS} more {name} are refused.")
    return f"Nothing was stored. Fix or remove these {name} and send the batch again. {' '.join(listed)}"


def _flat_errors(detail: object) -> list[str]:
    if isinstance(detail, Mapping):
        return [f"{field}: {message}" for field, errors in detail.items() for message in _flat_errors(errors)]
    if isinstance(detail, list):
        return [message for errors in detail for message in _flat_errors(errors)]
    return [str(detail)]


class BatchListField(LengthFirstListField):
    """A list that is stored whole or not at all, so its error names every bad item."""

    def to_internal_value(self, data: Any) -> list[Any]:
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError as error:
            if not isinstance(error.detail, dict):
                raise
            reasons = {int(index): " ".join(_flat_errors(errors)) for index, errors in error.detail.items()}
            raise serializers.ValidationError(refused_items_message(str(self.field_name), reasons))
