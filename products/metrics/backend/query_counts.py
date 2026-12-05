"""Per-metric query counts, so that a team can see which metrics its queries read and which they never read."""

import datetime as dt
from collections import Counter
from collections.abc import Iterable, Mapping
from uuid import UUID

from django.db import DatabaseError, connections, router, transaction
from django.db.models import Max, Sum
from django.utils import timezone

import structlog
from psycopg.errors import LockNotAvailable

from posthog.exceptions_capture import capture_exception
from posthog.models import Team

from products.metrics.backend.facade.contracts import DEFAULT_QUERY_COUNT_DAYS, MAX_PROMQL_LENGTH, MetricQueryCount
from products.metrics.backend.models import MetricDailyQueryCount

logger = structlog.get_logger(__name__)

_MAX_METRIC_NAME_LENGTH = MetricDailyQueryCount._meta.get_field("metric_name").max_length or 0
_MAX_METRICS_PER_QUERY = 50
# Snuffle serves the buckets of a stored histogram `<name>` as the virtual series `<name>_bucket`.
_HISTOGRAM_BUCKET_SUFFIX = "_bucket"


def record_metric_queries(team: Team, metric_names: Iterable[str]) -> None:
    """Count one query for each distinct metric name. A failure is logged and never reaches the query."""
    _record_counts(team, dict.fromkeys(_counted_names(metric_names), 1))


def _counted_names(metric_names: Iterable[str]) -> list[str]:
    return sorted({name for name in metric_names if name and len(name) <= _MAX_METRIC_NAME_LENGTH})[
        :_MAX_METRICS_PER_QUERY
    ]


def _record_counts(team: Team, counts: Mapping[str, int]) -> None:
    # Sorted, so that two concurrent upserts lock the rows of a team in the same order and cannot deadlock.
    names = sorted(counts)
    if not names:
        return
    # The model is scoped to the root team, so the rows of an environment belong to its parent team.
    team_id = team.parent_team_id or team.pk
    now = timezone.now()
    table = MetricDailyQueryCount._meta.db_table  # Trusted: from Django ORM metadata
    values = ", ".join(["(%s, %s, %s, %s, %s, %s)"] * len(names))
    params: list[UUID | int | str | dt.date | dt.datetime] = []
    for name in names:
        params.extend([MetricDailyQueryCount._meta.pk.get_default(), team_id, name, now.date(), counts[name], now])
    # One statement adds to the row of the day or creates it, so concurrent queries do not lose counts.
    sql = f"""
        INSERT INTO {table} (id, team_id, metric_name, date, query_count, last_queried_at)
        VALUES {values}
        ON CONFLICT (team_id, metric_name, date) DO UPDATE SET
            query_count = {table}.query_count + EXCLUDED.query_count,
            last_queried_at = GREATEST({table}.last_queried_at, EXCLUDED.last_queried_at)
    """
    using = router.db_for_write(MetricDailyQueryCount)
    owns_transaction = not connections[using].in_atomic_block
    try:
        # The savepoint keeps a failed write from breaking a transaction that the caller holds open.
        with transaction.atomic(using=using), connections[using].cursor() as cursor:
            if owns_transaction:
                # Fail fast on a held row. SET LOCAL would outlive a caller's transaction, so only set it in ours.
                cursor.execute("SET LOCAL lock_timeout = '100ms'")
            cursor.execute(sql, params)
    except DatabaseError as error:
        lock_timeout = isinstance(error.__cause__, LockNotAvailable)
        logger.warning(
            "metric_query_count_write_failed", team_id=team_id, metric_count=len(names), lock_timeout=lock_timeout
        )
        # A lock timeout is the fail fast above working as intended, so only other failures are errors.
        if not lock_timeout:
            capture_exception(error)


def record_promql_query(team: Team, expr: str) -> None:
    """Count one query for each metric that a PromQL expression selects."""
    record_promql_queries(team, [expr])


def record_promql_queries(team: Team, exprs: Iterable[str]) -> None:
    """Count each expression as one query of every metric it selects, in one write.

    An expression longer than the API accepts does not count, so that tokenizing it stays cheap.
    """
    # promql_text imports the promql module, which imports this module, so a module-level import is circular.
    from products.metrics.backend.dashboard_import.promql_text import metric_names  # noqa: PLC0415

    counts: Counter[str] = Counter()
    for expr in exprs:
        if len(expr) <= MAX_PROMQL_LENGTH:
            counts.update(
                _counted_names(name.removesuffix(_HISTOGRAM_BUCKET_SUFFIX) or name for name in metric_names(expr))
            )
    _record_counts(team, counts)


def list_metric_query_counts(
    team: Team, *, days: int = DEFAULT_QUERY_COUNT_DAYS, limit: int = 100
) -> list[MetricQueryCount]:
    """The query counts of the last `days` UTC days, today included, with the most queried metric first."""
    since = timezone.now().date() - dt.timedelta(days=days - 1)
    rows = (
        MetricDailyQueryCount.objects.for_team(team.parent_team_id or team.pk, canonical=True)
        .filter(date__gte=since)
        .values("metric_name")
        .annotate(total=Sum("query_count"), last=Max("last_queried_at"))
        .order_by("-total", "metric_name")[:limit]
    )
    return [
        MetricQueryCount(metric_name=row["metric_name"], query_count=row["total"], last_queried_at=row["last"])
        for row in rows
    ]
