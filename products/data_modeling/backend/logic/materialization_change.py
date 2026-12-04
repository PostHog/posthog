from typing import Any

from products.data_modeling.backend.facade.contracts import MaterializationChange
from products.data_modeling.backend.logic.incremental import (
    definition_fingerprint,
    get_incremental_state,
    parse_incremental_config,
)
from products.data_modeling.backend.logic.snapshot import (
    has_recorded_history,
    needs_history_reset,
    parse_snapshot_config,
)


def check_materialization_change(
    saved_query: Any, *, query: dict | None, incremental_config: Any, snapshot_config: Any
) -> MaterializationChange:
    """Preview what saving these settings does to the stored table. Mirrors what a run decides:
    an incremental run rebuilds when the definition fingerprint stops matching the stored one.

    Column changes that delete history are left to the save, which knows the new query's columns."""
    return MaterializationChange(
        rebuilds=_rebuilds(saved_query, query, incremental_config),
        history_reset_reason=_history_reset_reason(saved_query, snapshot_config),
    )


def _rebuilds(saved_query: Any, query: dict | None, incremental_config: Any) -> bool:
    config = parse_incremental_config(incremental_config)
    if config is None:
        return False
    stored = get_incremental_state(saved_query).definition_fingerprint
    return stored is None or definition_fingerprint(query, config) != stored


def _history_reset_reason(saved_query: Any, snapshot_config: Any) -> str | None:
    if not has_recorded_history(saved_query):
        return None
    old = parse_snapshot_config(saved_query.snapshot_config)
    new = parse_snapshot_config(snapshot_config)
    if old is not None and new is None:
        return "Turning off history stops recording changes."
    if needs_history_reset(old, new):
        return "Changing the unique key rebuilds the table."
    return None
