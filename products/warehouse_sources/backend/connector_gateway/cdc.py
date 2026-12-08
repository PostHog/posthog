"""The Django side of the CDC executor calls.

Each helper resolves the source to a `CDCTarget` with its engine's adapter, then runs the call
through the executor. The caller writes any result back to the model.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from products.warehouse_sources.backend.connector_gateway.cdc_args import (
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
)
from products.warehouse_sources.backend.connector_gateway.executor import get_executor
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import get_cdc_adapter_for_type
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget, read_active_cdc_tables
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import known_source_key

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config

logger = logging.getLogger(__name__)


def check_cdc_prerequisites_for_config(
    source_type: str,
    config: Config,
    team_id: int,
    *,
    management_mode: str,
    tables: list[str],
    setup: Mapping[str, Any],
) -> list[str]:
    """Check the prerequisites of a source that does not exist yet."""
    # Every new source is past the SSL cutoff.
    target = CDCTarget(source_id=None, source_type=source_type, team_id=team_id, config=config, require_ssl=True)
    return get_executor(team_id).cdc_check_prerequisites(
        known_source_key(source_type),
        target,
        CdcCheckPrerequisitesArgs(management_mode=management_mode, tables=tables, setup=setup),
    )


def check_cdc_prerequisites_for_source(
    source: ExternalDataSource,
    *,
    management_mode: str,
    tables: list[str],
    schema: str,
    setup: Mapping[str, Any],
) -> list[str]:
    target = _resolve(source)
    return get_executor(source.team_id).cdc_check_prerequisites(
        known_source_key(source.source_type),
        target,
        CdcCheckPrerequisitesArgs(management_mode=management_mode, tables=tables, setup=setup, default_schema=schema),
    )


def get_cdc_status(source: ExternalDataSource) -> dict[str, Any]:
    return get_executor(source.team_id).cdc_get_status(known_source_key(source.source_type), _resolve(source))


def setup_cdc_resources(source: ExternalDataSource, setup: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
    """The `cdc_*` fields to store on the source, or a user-facing error."""
    adapter = get_cdc_adapter_for_type(source.source_type)
    try:
        target = adapter.resolve_target(source)
    except Exception as e:
        # A source that cannot be read fails the setup with the adapter's message, as a failed connection does.
        logger.exception("Failed to read the source for CDC setup, source_id=%s", source.id)
        return {}, adapter.setup_error_message(e)
    return get_executor(source.team_id).cdc_setup_resources(
        known_source_key(source.source_type), target, CdcSetupResourcesArgs(setup=setup)
    )


def cleanup_cdc_resources(source: ExternalDataSource) -> None:
    """Best-effort drop of the change-stream resources PostHog owns for the source."""
    try:
        target = _resolve(source)
    except Exception:
        logger.exception("Failed to read the source for CDC cleanup (best-effort), source_id=%s", source.id)
        return
    get_executor(source.team_id).cdc_cleanup_resources(known_source_key(source.source_type), target)


def recreate_cdc_stream(source: ExternalDataSource, tables: list[str]) -> dict[str, Any]:
    """Recreate the lost change stream. Returns the `cdc_*` fields to store on the source."""
    return get_executor(source.team_id).cdc_recreate_stream(
        known_source_key(source.source_type), _resolve(source), CdcRecreateStreamArgs(tables=tables)
    )


def add_cdc_table(
    source: ExternalDataSource, schema: str, table: str, active_cdc_tables: list[str] | None = None
) -> None:
    """Add a table to the source's capture set. Raises when the table cannot join it.

    With no `active_cdc_tables`, the source's stored CDC tables are read.
    """
    target = _resolve(source)
    if active_cdc_tables is None:
        active_cdc_tables = read_active_cdc_tables(source.team_id, source.id, target.default_schema)
    get_executor(source.team_id).cdc_alter_tables(
        known_source_key(source.source_type),
        target,
        CdcAlterTablesArgs(
            table_schema=schema,
            table=table,
            add=True,
            active_cdc_tables=active_cdc_tables,
        ),
    )


def remove_cdc_table(source: ExternalDataSource, schema: str, table: str) -> None:
    """Best-effort removal of a table from the source's capture set."""
    try:
        target = _resolve(source)
    except Exception:
        logger.exception("Failed to read the source to remove a table from CDC, source_id=%s", source.id)
        return
    get_executor(source.team_id).cdc_alter_tables(
        known_source_key(source.source_type),
        target,
        CdcAlterTablesArgs(table_schema=schema, table=table, add=False, active_cdc_tables=[]),
    )


def _resolve(source: ExternalDataSource) -> CDCTarget:
    return get_cdc_adapter_for_type(source.source_type).resolve_target(source)
