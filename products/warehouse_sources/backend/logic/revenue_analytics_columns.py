from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import fold_column_name
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

REVENUE_ANALYTICS_LOCK_REASON = "Required by Revenue analytics"


@frozen
class RevenueAnalyticsSchemaColumnConfig:
    name: str
    enabled_columns: tuple[str, ...] | None = None
    masked_columns: tuple[str, ...] = ()
    known_columns: tuple[str, ...] = ()
    synced_columns: tuple[str, ...] | None = None


@frozen
class RevenueAnalyticsSchemaIssue:
    schema_name: str
    excluded: tuple[str, ...]
    masked: tuple[str, ...]
    unsynced: tuple[str, ...] = ()


def source_supports_revenue_analytics(source_type: str) -> bool:
    try:
        source_impl = SourceRegistry.get_source(source_type)
    except Exception:
        return False
    return bool(source_impl.supports_revenue_analytics)


def is_revenue_analytics_enabled_for_source(source_type: str, config_enabled: bool | None) -> bool:
    if not source_supports_revenue_analytics(source_type):
        return False
    return True if config_enabled is None else bool(config_enabled)


def is_revenue_analytics_enabled(source: ExternalDataSource) -> bool:
    if not source_supports_revenue_analytics(source.source_type):
        return False

    from products.data_warehouse.backend.facade.models import ExternalDataSourceRevenueAnalyticsConfig  # noqa: PLC0415

    try:
        config_enabled: bool | None = bool(source.revenue_analytics_config.enabled)
    except ExternalDataSourceRevenueAnalyticsConfig.DoesNotExist:
        config_enabled = None
    return is_revenue_analytics_enabled_for_source(source.source_type, config_enabled)


def revenue_analytics_required_columns_for_schema(
    source_type: str, schema_name: str, *, revenue_analytics_enabled: bool
) -> tuple[str, ...]:
    if not revenue_analytics_enabled:
        return ()
    try:
        source = SourceRegistry.get_source(source_type)
    except Exception:
        return ()
    return tuple(source.revenue_analytics_required_columns(schema_name))


def missing_required_columns_for_selection(
    required_columns: Iterable[str],
    enabled_columns: Sequence[str] | None,
    known_columns: Iterable[str] | None = None,
) -> list[str]:
    if enabled_columns is None:
        return []
    required = list(required_columns)
    if not required:
        return []
    known_folded = {fold_column_name(col) for col in (known_columns or []) if col}
    enabled_folded = {fold_column_name(col) for col in enabled_columns}
    missing = [
        col
        for col in required
        if (not known_folded or fold_column_name(col) in known_folded) and fold_column_name(col) not in enabled_folded
    ]
    return sorted(missing)


def masked_required_columns(
    required_columns: Iterable[str],
    masked_columns: Iterable[str] | None,
) -> list[str]:
    if not masked_columns:
        return []
    masked_folded = {fold_column_name(col) for col in masked_columns}
    return sorted(col for col in required_columns if fold_column_name(col) in masked_folded)


def collect_revenue_analytics_column_issues(
    source_type: str, schemas: Sequence[RevenueAnalyticsSchemaColumnConfig]
) -> list[RevenueAnalyticsSchemaIssue]:
    issues: list[RevenueAnalyticsSchemaIssue] = []
    for schema in sorted(schemas, key=lambda s: s.name):
        required = revenue_analytics_required_columns_for_schema(
            source_type, schema.name, revenue_analytics_enabled=True
        )
        if not required:
            continue
        excluded = tuple(missing_required_columns_for_selection(required, schema.enabled_columns, schema.known_columns))
        masked = tuple(masked_required_columns(required, schema.masked_columns))
        excluded_set = set(excluded)
        unsynced = (
            tuple(
                col
                for col in missing_required_columns_for_selection(required, schema.synced_columns, schema.known_columns)
                if col not in excluded_set
            )
            if schema.synced_columns is not None
            else ()
        )
        if excluded or masked or unsynced:
            issues.append(
                RevenueAnalyticsSchemaIssue(
                    schema_name=schema.name, excluded=excluded, masked=masked, unsynced=unsynced
                )
            )
    return issues


def format_revenue_analytics_enable_error(issues: Sequence[RevenueAnalyticsSchemaIssue]) -> str | None:
    if not issues:
        return None
    has_excluded = any(issue.excluded for issue in issues)
    has_masked = any(issue.masked for issue in issues)
    has_unsynced = any(issue.unsynced for issue in issues)
    parts: list[str] = []
    for issue in issues:
        details: list[str] = []
        if issue.excluded:
            details.append(f"excluded: {', '.join(issue.excluded)}")
        if issue.masked:
            details.append(f"masked: {', '.join(issue.masked)}")
        if issue.unsynced:
            details.append(f"not yet synced: {', '.join(issue.unsynced)}")
        parts.append(f"{issue.schema_name} ({'; '.join(details)})")
    summary = ", ".join(parts)

    states: list[str] = []
    actions: list[str] = []
    if has_excluded:
        states.append("excluded")
        actions.append("re-enable")
    if has_masked:
        states.append("masked")
        actions.append("unmask")
    if has_unsynced:
        states.append("not yet synced")

    if len(states) == 1:
        state_text = states[0]
    elif len(states) == 2:
        state_text = f"{states[0]} or {states[1]}"
    else:
        state_text = f"{states[0]}, {states[1]}, or {states[2]}"

    if actions:
        action_text = (
            f"{' and '.join(actions).capitalize()} these columns in each schema's Columns and filters settings"
        )
        if has_unsynced:
            action_text += " and run a sync to restore missing columns"
    else:
        action_text = "Sync each affected schema to restore the missing columns"

    return f"Cannot enable Revenue analytics because required columns are {state_text}: {summary}. {action_text}, then try again."


def revenue_analytics_enable_error(
    source_type: str, schemas: Sequence[RevenueAnalyticsSchemaColumnConfig]
) -> str | None:
    return format_revenue_analytics_enable_error(collect_revenue_analytics_column_issues(source_type, schemas))
