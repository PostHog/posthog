"""The values a CDC operation needs from a source, resolved before the operation runs.

An adapter reads the source model once, in `resolve_target`, which runs in Django. Every other
adapter operation takes the `CDCTarget`, so it can run where there is no database access.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from uuid import UUID

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore, UnreadableSourceInputsError
from products.warehouse_sources.backend.temporal.data_imports.cdc.types import CDCJobInputsUnreadableError

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
    from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import CDCSourceAdapter
    from products.warehouse_sources.backend.temporal.data_imports.cdc.types import CDCConfig
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config

CDC_SETTING_PREFIX = "cdc_"


@frozen
class CDCTarget:
    """A source as a CDC operation sees it.

    `source_id` is None for a check that runs before the source exists. The engine parses
    `cdc_settings` (the source's stored `cdc_*` values) into its own config.
    """

    source_id: str | None
    source_type: str
    team_id: int
    config: Config = dataclasses.field(repr=False)
    require_ssl: bool
    cdc_settings: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    default_schema: str = "public"


def read_source_settings(source: ExternalDataSource) -> dict[str, Any]:
    """The source's stored settings. Reads no connection field."""
    try:
        return SourceInputsStore.load_settings(source)
    except UnreadableSourceInputsError as e:
        raise CDCJobInputsUnreadableError(str(e)) from e


def cdc_settings_from(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The `cdc_*` values of the source's stored settings."""
    return {key: value for key, value in settings.items() if key.startswith(CDC_SETTING_PREFIX)}


def default_schema_from(settings: Mapping[str, Any]) -> str:
    raw = settings.get("schema")
    return raw.strip() if isinstance(raw, str) and raw.strip() else "public"


def read_cdc_settings(source: ExternalDataSource) -> dict[str, Any]:
    """The source's stored `cdc_*` values. Reads no connection field."""
    return cdc_settings_from(read_source_settings(source))


def read_cdc_config(adapter: CDCSourceAdapter[Any], source: ExternalDataSource) -> CDCConfig:
    """The source's CDC config, read without its credentials."""
    return adapter.parse_cdc_settings(read_cdc_settings(source))


def read_active_cdc_tables(team_id: int, source_id: UUID | str, default_schema: str) -> list[str]:
    """The `schema.table` names of the source's CDC tables with sync on."""
    # Deferred: the models import the source registry, which imports the adapters.
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
    from products.warehouse_sources.backend.temporal.data_imports.cdc.naming import cdc_qualified_table_name

    active_cdc_schemas = ExternalDataSchema.objects.filter(
        team_id=team_id,
        source_id=source_id,
        sync_type=ExternalDataSchema.SyncType.CDC,
        should_sync=True,
    ).exclude(deleted=True)
    return [cdc_qualified_table_name(schema, default_schema) for schema in active_cdc_schemas]


@contextmanager
def management_connection_for_source(
    adapter: CDCSourceAdapter[Any], source: ExternalDataSource, connect_timeout: int = 15
) -> Iterator[tuple[Any, CDCTarget]]:
    """Resolve the source's target and open a management connection with it.

    Both happen as the block is entered, where the adapter used to read the source.
    """
    target = adapter.resolve_target(source)
    with adapter.management_connection(target, connect_timeout=connect_timeout) as conn:
        yield conn, target
