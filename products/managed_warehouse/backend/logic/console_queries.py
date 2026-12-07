"""Query history, cancel and storage for the managed warehouse console."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog

from products.managed_warehouse.backend.facade.contracts import (
    ControlPlaneRejectedError,
    ControlPlaneUnavailableError,
    ControlPlaneUpstreamError,
    QueryHistoryPage,
    QueryHistoryRow,
    QueryNotFoundError,
    StorageOverview,
    StorageTableUsage,
    WarehouseNotFoundError,
)
from products.managed_warehouse.backend.logic import console_pricing
from products.managed_warehouse.backend.logic.console_labels import (
    SCHEMA_DISCOVERY_PRINCIPAL_PREFIX,
    member_display_names,
    principal_label,
    principal_team_ids,
    source_label,
    sql_editor_user_ids,
    team_display_names,
)
from products.managed_warehouse.backend.logic.console_upstream import call_control_plane, malformed_body_guard
from products.managed_warehouse.backend.presentation import hogtower

logger = structlog.get_logger(__name__)


def _opt_int(value: Any) -> int | None:
    return int(value) if value is not None else None


def _billable_bytes(row: dict[str, Any]) -> int:
    # hogtower reports only whether the query is billable. A billable query bills every scanned byte.
    return int(row.get("logical_bytes_scanned") or 0) if row.get("billable") else 0


def list_query_history(
    organization_id: str,
    *,
    date_from: datetime | None,
    date_to: datetime | None,
    principal: str | None,
    source: str | None,
    state: str | None,
    team_id: int | None,
    limit: int | None,
    cursor: str | None,
    include_internal: bool = False,
) -> QueryHistoryPage:
    """A page of finished queries of the whole organization.

    Queries PostHog runs itself to list tables are left out unless ``include_internal``.
    """
    params: dict[str, Any] = {
        "from": date_from.isoformat() if date_from else None,
        "to": date_to.isoformat() if date_to else None,
        "principal": principal,
        "source": source,
        "state": state,
        "team_id": team_id,
        "limit": limit,
        "cursor": cursor,
        # The control plane takes only true or false and rejects an empty value, so false is left out.
        "include_internal": "true" if include_internal else None,
    }
    body = call_control_plane(
        lambda: hogtower.list_query_history(
            organization_id, params={k: v for k, v in params.items() if v not in (None, "")}
        )
    )
    with malformed_body_guard():
        rows = body.get("queries", [])
        principals = [str(r["principal"]) for r in rows]
        member_names = member_display_names(organization_id, sql_editor_user_ids(principals))
        team_names = team_display_names(organization_id, principal_team_ids(principals))
        history_rows = (_history_row(r, member_names, team_names) for r in rows)
        # Filtering here as well covers rows stored before the control plane marked them, and a control plane
        # that ignores the parameter. A page can therefore come back shorter than ``limit``.
        return QueryHistoryPage(
            queries=tuple(r for r in history_rows if include_internal or not r.internal),
            next_cursor=body.get("next_cursor") or None,
        )


def _history_row(r: dict[str, Any], member_names: dict[int, str], team_names: dict[int, str]) -> QueryHistoryRow:
    team_id = _opt_int(r.get("team_id"))
    return QueryHistoryRow(
        id=int(r["id"]),
        query_id=str(r["query_id"]),
        principal=str(r["principal"]),
        principal_label=principal_label(str(r["principal"]), member_names, team_names),
        team_id=team_id,
        source=str(r.get("source") or ""),
        source_label=source_label(str(r.get("source") or "")),
        state=str(r["state"]),
        error_code=r.get("error_code"),
        error_type=r.get("error_type"),
        created_at=r.get("created_at"),
        completed_at=r.get("completed_at"),
        elapsed_ms=_opt_int(r.get("elapsed_ms")),
        queued_ms=_opt_int(r.get("queued_ms")),
        logical_bytes_scanned=int(r.get("logical_bytes_scanned") or 0),
        billable=bool(r.get("billable")),
        billable_bytes=_billable_bytes(r),
        cpu_seconds=r.get("cpu_seconds"),
        query=str(r.get("query") or ""),
        internal=bool(r.get("internal")) or str(r["principal"]).startswith(SCHEMA_DISCOVERY_PRINCIPAL_PREFIX),
        estimated_cost_usd=Decimal(_billable_bytes(r))
        / Decimal(console_pricing.TIB)
        * console_pricing.COMPUTE_USD_PER_TIB,
    )


def cancel_query(organization_id: str, query_id: str, *, principal: str | None = None) -> None:
    """Cancel a running query. With ``principal``, hogtower refuses unless the query runs as that principal."""
    call_control_plane(
        lambda: hogtower.cancel_query(organization_id, query_id, principal=principal),
        not_found=QueryNotFoundError,
        expect_json=False,
    )


def _storage_table_usages(body: dict[str, Any]) -> tuple[StorageTableUsage, ...]:
    return tuple(
        StorageTableUsage(
            schema=str(t["schema"]),
            table=str(t["table"]),
            data_bytes=int(t.get("data_bytes") or 0),
            delete_bytes=int(t.get("delete_bytes") or 0),
            file_count=int(t.get("file_count") or 0),
            row_count=int(t.get("row_count") or 0),
            last_modified_at=t.get("last_modified_at"),
        )
        for t in body.get("tables", [])
    )


def list_storage_table_usages(organization_id: str) -> tuple[StorageTableUsage, ...]:
    """The stored size of every table. Skips the maintenance request that ``get_storage_overview`` makes."""
    body = call_control_plane(lambda: hogtower.list_storage_tables(organization_id))
    with malformed_body_guard():
        return _storage_table_usages(body)


def get_storage_overview(organization_id: str) -> StorageOverview:
    body = call_control_plane(lambda: hogtower.list_storage_tables(organization_id))
    maintenance: dict[str, Any] | None
    try:
        maintenance = call_control_plane(
            lambda: hogtower.get_maintenance(organization_id, timeout=hogtower.CONSOLE_SECONDARY_TIMEOUT_SECONDS)
        )
    except (
        ControlPlaneUpstreamError,
        ControlPlaneUnavailableError,
        ControlPlaneRejectedError,
        WarehouseNotFoundError,
    ) as error:
        logger.warning(
            "managed_warehouse_maintenance_unavailable",
            organization_id=organization_id,
            error_type=type(error).__name__,
        )
        maintenance = None
    with malformed_body_guard():
        return StorageOverview(
            tables=_storage_table_usages(body),
            total_bytes=int(body.get("total_bytes") or 0),
            pending_deletion_files=int(body.get("pending_deletion_files") or 0),
            read_at=body.get("read_at"),
            maintenance=maintenance,
        )
