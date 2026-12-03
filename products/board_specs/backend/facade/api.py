"""Validate and upgrade a `dashboard-v2` board document without importing dashboards.

Any product that stores a board document checks it here before saving.
"""

from pydantic import JsonValue

from ..logic import schema

CURRENT_SCHEMA_VERSION = schema.CURRENT_SCHEMA_VERSION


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
