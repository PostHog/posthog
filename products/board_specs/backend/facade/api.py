"""Validate and upgrade a `dashboard-v2` board document without importing dashboards.

Any product that stores a board document checks it here before saving.
"""

from pydantic import JsonValue

from ..logic import schema


def prepare(spec: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Check, upgrade and size-check a document before it is saved. Raises `BoardSpecInvalid`."""
    # Storability first: it bounds nesting, and the size check serializes the document, which recurses per level.
    check_storable(spec)
    spec = upgrade(spec)
    check_size(spec)
    schema.check_description(spec)
    return spec


def upgrade(spec: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return schema.upgrade(spec)


def check_size(spec: dict[str, JsonValue]) -> None:
    schema.check_size(spec)


def check_storable(spec: JsonValue) -> None:
    schema.check_storable(spec)


def title_of(spec: dict[str, JsonValue]) -> str:
    return schema.title_of(spec)


def tags_of(spec: dict[str, JsonValue]) -> list[str]:
    return schema.tags_of(spec)


def folder_of(spec: dict[str, JsonValue]) -> str:
    return schema.folder_of(spec)
