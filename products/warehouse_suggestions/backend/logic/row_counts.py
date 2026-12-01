import hashlib
from datetime import timedelta
from typing import TYPE_CHECKING, Optional
from uuid import UUID

from django.core.cache import cache

from posthog.clickhouse.workload import Workload

from products.data_modeling.backend.facade.api import row_count_fits_the_unique_key_budget

from .rules import MaterializeRules

if TYPE_CHECKING:
    from posthog.models import User

ROW_COUNT_KEY_PREFIX = "warehouse_suggestions:incremental_row_count"


def remembered_row_count_fit(team_id: int, saved_query_id: UUID, sql: str) -> bool | None:
    return cache.get(_row_count_key(team_id, saved_query_id, sql))


def count_and_remember_row_count_fit(
    team_id: int,
    saved_query_id: UUID,
    sql: str,
    rules: MaterializeRules,
    *,
    workload: Workload,
    user: Optional["User"] = None,
) -> bool:
    fits = row_count_fits_the_unique_key_budget(
        team_id, sql, max_seconds=rules.incremental_row_count_seconds, workload=workload, user=user
    )
    if fits and user is not None:
        return fits
    remember_for = timedelta(days=rules.incremental_row_count_remember_days)
    cache.set(_row_count_key(team_id, saved_query_id, sql), fits, timeout=int(remember_for.total_seconds()))
    return fits


def _row_count_key(team_id: int, saved_query_id: UUID, sql: str) -> str:
    query_hash = hashlib.sha256(sql.encode()).hexdigest()
    return f"{ROW_COUNT_KEY_PREFIX}:{team_id}:{saved_query_id}:{query_hash}"
