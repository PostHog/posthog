"""How often the warehouse tables behind an inbox source sync.

A warehouse-backed source stores one frequency in `config.sync_frequency` and applies it to the syncing
tables that emit its records. It is applied at three moments:

- Turning the source on stores the default (1 hour) when no value is set, and shortens slower tables to the stored value.
- Saving a new value sets every table to it, so it can also slow tables down.
- A table's first import while the source is on shortens that table to the stored value, so a table added
  later, such as a new GitHub repository, keeps up with the rest instead of keeping the warehouse default.

Only shortening outside an explicit save means a cadence someone set in the warehouse is never reverted.
The inbox leaves full-refresh tables, CDC tables, and tables already faster than its fastest option alone.
"""

from collections.abc import Collection
from datetime import timedelta
from typing import Any
from uuid import UUID

import structlog

from posthog.exceptions_capture import capture_exception

from products.signals.backend.contracts import SOURCE_SYNC_FREQUENCIES, SYNC_FREQUENCY_KEY
from products.warehouse_sources.backend.facade import api as warehouse_api
from products.warehouse_sources.backend.facade.contracts import ExternalDataSchema
from products.warehouse_sources.backend.facade.models import sync_frequency_to_sync_frequency_interval
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

logger = structlog.get_logger(__name__)

_FASTEST_SOURCE_INTERVAL = timedelta(minutes=15)
_WAREHOUSE_SOURCE_TYPES = frozenset(source_type.value for source_type in ExternalDataSourceType)
_UNTOUCHED_SYNC_TYPES = frozenset({None, "full_refresh", "cdc"})


def warehouse_source_types(source_product: str, source_type: str) -> frozenset[str]:
    """The warehouse source types whose tables emit this inbox source's records. Empty for a source the warehouse doesn't feed."""
    # The emission package registers every emitter on import, so it stays off the web path until a source needs it.
    from products.signals.backend.emission.registry import warehouse_source_types_for  # noqa: PLC0415

    return frozenset(warehouse_source_types_for(source_product, source_type) & _WAREHOUSE_SOURCE_TYPES)


def stored_interval(config: object) -> timedelta | None:
    """The frequency a source config stores, or None when it stores none or an unreadable one."""
    value = config.get(SYNC_FREQUENCY_KEY) if isinstance(config, dict) else None
    if value not in SOURCE_SYNC_FREQUENCIES:
        return None
    return sync_frequency_to_sync_frequency_interval(value)


def source_tables(team_id: int, source_product: str, source_type: str) -> list[ExternalDataSchema]:
    """The syncing warehouse tables that emit this source's records, across every connected warehouse source."""
    source_types = warehouse_source_types(source_product, source_type)
    if not source_types:
        return []
    from products.signals.backend.emission.registry import get_signal_source_identity  # noqa: PLC0415

    return [
        schema
        for schema in warehouse_api.list_syncing_schemas(team_id, source_types)
        if schema.source_type is not None
        and get_signal_source_identity(schema.source_type, schema.name) == (source_product, source_type)
    ]


def needs_change(schema: ExternalDataSchema, interval: timedelta, *, shorten_only: bool) -> bool:
    current = schema.sync_frequency_interval
    if schema.sync_type in _UNTOUCHED_SYNC_TYPES or current is None or current < _FASTEST_SOURCE_INTERVAL:
        return False
    if shorten_only:
        return interval < current
    return interval != current


def tables_to_change(
    team_id: int, source_product: str, source_type: str, interval: timedelta, *, shorten_only: bool
) -> list[ExternalDataSchema]:
    return [
        schema
        for schema in source_tables(team_id, source_product, source_type)
        if needs_change(schema, interval, shorten_only=shorten_only)
    ]


def apply_interval(team_id: int, schema_ids: Collection[UUID], interval: timedelta, *, source: str) -> int:
    """Set each table to the interval, best effort, and return how many changed."""
    changed = 0
    for schema_id in schema_ids:
        try:
            if warehouse_api.set_schema_sync_frequency(team_id, schema_id, interval):
                changed += 1
        except Exception as error:
            capture_exception(error)
            logger.exception(
                "Could not apply the inbox source sync frequency to a table",
                team_id=team_id,
                schema_id=str(schema_id),
                source=source,
            )
    return changed


def apply_to_first_import(team_id: int, schema_id: UUID, source_config: dict[str, Any]) -> bool:
    """Shorten a table to its source's stored frequency on the table's first import. Returns whether it changed."""
    interval = stored_interval(source_config)
    if interval is None:
        return False
    schema = warehouse_api.get_schema(schema_id, team_id)
    if not schema.should_sync or not needs_change(schema, interval, shorten_only=True):
        return False
    return apply_interval(team_id, [schema_id], interval, source="first_import") > 0
