"""The Django side of the CDC executor calls.

Each helper reads the source model, then hands plain values to the executor. The caller writes any
result back to the model.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from products.warehouse_sources.backend.connector_gateway.executor import get_executor
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import known_source_key
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import (
    _slot_setup_error_message,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.slot_manager import (
    resolve_cdc_target,
)

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

logger = logging.getLogger(__name__)


def check_cdc_prerequisites_for_source(
    source: ExternalDataSource,
    *,
    management_mode: str,
    tables: list[str],
    schema: str,
    setup: Mapping[str, Any],
) -> list[str]:
    target = resolve_cdc_target(source)
    return get_executor(source.team_id).cdc_check_prerequisites(
        known_source_key(source.source_type),
        target.config,
        source.team_id,
        management_mode=management_mode,
        tables=tables,
        setup=setup,
        require_ssl=target.require_ssl,
        source_id=target.source_id,
        schema=schema,
    )


def get_cdc_status(source: ExternalDataSource) -> dict[str, Any]:
    target = resolve_cdc_target(source)
    return get_executor(source.team_id).cdc_get_status(
        known_source_key(source.source_type),
        target.config,
        source.team_id,
        source_id=target.source_id,
        cdc_settings=target.cdc_settings,
        require_ssl=target.require_ssl,
    )


def setup_cdc_resources(source: ExternalDataSource, setup: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
    """The `cdc_*` fields to store on the source, or a user-facing error."""
    try:
        target = resolve_cdc_target(source)
    except Exception as e:
        # The adapter reported an unreadable connection config as a failed setup before the read
        # moved out of it, so keep that answer.
        logger.exception("Failed to read the source's connection config for CDC setup: %s", e)
        return {}, _slot_setup_error_message(e)
    return get_executor(source.team_id).cdc_setup_resources(
        known_source_key(source.source_type),
        target.config,
        source.team_id,
        source_id=target.source_id,
        setup=setup,
        require_ssl=target.require_ssl,
    )


def cleanup_cdc_resources(source: ExternalDataSource) -> None:
    """Best-effort drop of the slot and publication PostHog owns for the source."""
    try:
        target = resolve_cdc_target(source)
    except Exception:
        logger.exception(
            "Failed to read the source's connection config for CDC cleanup (best-effort), source_id=%s", source.id
        )
        return
    get_executor(source.team_id).cdc_cleanup_resources(
        known_source_key(source.source_type),
        target.config,
        source.team_id,
        source_id=target.source_id,
        cdc_settings=target.cdc_settings,
        require_ssl=target.require_ssl,
    )


def recreate_cdc_stream(source: ExternalDataSource, tables: list[str]) -> dict[str, Any]:
    """Recreate the lost slot; returns the `cdc_*` fields to store on the source."""
    target = resolve_cdc_target(source)
    return get_executor(source.team_id).cdc_recreate_stream(
        known_source_key(source.source_type),
        target.config,
        source.team_id,
        source_id=target.source_id,
        cdc_settings=target.cdc_settings,
        default_schema=target.default_schema,
        tables=tables,
        require_ssl=target.require_ssl,
    )
