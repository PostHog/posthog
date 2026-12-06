import hashlib
from datetime import timedelta
from typing import TYPE_CHECKING, Optional
from uuid import UUID

from django.core.cache import cache

from posthog.clickhouse.workload import Workload

from products.data_modeling.backend.facade.api import RowCountOutcome, check_row_count_against_the_unique_key_budget

from .rules import MaterializeRules

if TYPE_CHECKING:
    from posthog.models import User

ROW_COUNT_KEY_PREFIX = "warehouse_suggestions:incremental_row_count"


def remembered_row_count(team_id: int, saved_query_id: UUID, sql: str) -> RowCountOutcome | None:
    remembered = cache.get(_row_count_key(team_id, saved_query_id, sql))
    return RowCountOutcome(remembered) if remembered in RowCountOutcome.values else None


def count_and_remember_row_count(
    team_id: int,
    saved_query_id: UUID,
    sql: str,
    rules: MaterializeRules,
    *,
    workload: Workload,
    user: Optional["User"] = None,
) -> RowCountOutcome:
    outcome = check_row_count_against_the_unique_key_budget(
        team_id, sql, max_seconds=rules.incremental_row_count_seconds, workload=workload, user=user
    )
    if outcome == RowCountOutcome.FITS and user is not None:
        return outcome
    cache.set(_row_count_key(team_id, saved_query_id, sql), outcome.value, timeout=_remember_seconds(outcome, rules))
    return outcome


def _remember_seconds(outcome: RowCountOutcome, rules: MaterializeRules) -> int:
    if outcome == RowCountOutcome.NOT_FINISHED:
        return int(timedelta(minutes=rules.incremental_row_count_retry_after_minutes).total_seconds())
    return int(timedelta(days=rules.incremental_row_count_remember_days).total_seconds())


def _row_count_key(team_id: int, saved_query_id: UUID, sql: str) -> str:
    query_hash = hashlib.sha256(sql.encode()).hexdigest()
    return f"{ROW_COUNT_KEY_PREFIX}:{team_id}:{saved_query_id}:{query_hash}"
