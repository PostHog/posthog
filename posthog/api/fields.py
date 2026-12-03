"""Reusable DRF serializer fields shared across the API.

Add generic, endpoint-agnostic serializer field types here so viewsets can
reuse them instead of redefining local copies.
"""

import json
from functools import cached_property
from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.fields import empty


class OrganizationAdminCharField(serializers.CharField):
    @cached_property
    def _can_read(self) -> bool:
        from posthog.permissions import (  # noqa: PLC0415
            OrganizationAdminReadPermissions,
            get_authenticator_scoped_team_ids,
        )

        view = self.context.get("view")
        return bool(
            view
            and not get_authenticator_scoped_team_ids(view.request.successful_authenticator)
            and OrganizationAdminReadPermissions().has_permission(view.request, view)
        )

    def get_attribute(self, instance: object) -> str | None:
        if self._can_read:
            return super().get_attribute(instance)
        return None if self.allow_null else ""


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
