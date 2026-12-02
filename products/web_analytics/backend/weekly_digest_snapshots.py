from collections.abc import Sequence
from datetime import datetime, timedelta

from django.utils import timezone

from posthog.schema import DateRange, WebStatsBreakdown

from posthog.models import Team

from products.web_analytics.backend import weekly_digest
from products.web_analytics.backend.models import WebAnalyticsDigestSnapshot

SNAPSHOT_ROWS = 50
SECTION_ROWS = 5
SNAPSHOT_RETENTION = timedelta(weeks=8)


def _stats_rows(team: Team, breakdown: WebStatsBreakdown, compare: bool, date_range: DateRange) -> list:
    return weekly_digest.run_stats_table_query(
        team, breakdown, SNAPSHOT_ROWS, date_range, compare, bypass_warehouse_access_control=True
    ).results


def _visitors_by_breakdown(rows: Sequence) -> dict[str, int]:
    return {row[0]: row[1][0] for row in rows if row[0] is not None}


def _with_previous(rows: Sequence, previous_visitors: dict[str, int]) -> list:
    return [[row[0], (row[1][0], previous_visitors.get(row[0]))] for row in rows]


def build_team_digest_with_snapshot(team: Team, *, anchor: datetime, persist: bool = True, days: int = 7) -> dict:
    current = weekly_digest.digest_period(team, days, now=anchor)
    previous = weekly_digest.digest_period(team, days, now=anchor - timedelta(days=days))
    last_week = (
        WebAnalyticsDigestSnapshot.objects.for_team(team.pk)
        .filter(period_start=previous.date_from(), period_end=previous.date_to())
        .first()
    )
    compare = last_week is None
    date_range = weekly_digest.explicit_date_range(current)

    overview = weekly_digest.run_overview_query(team, date_range, compare, bypass_warehouse_access_control=True)
    page_rows = _stats_rows(team, WebStatsBreakdown.PAGE, compare, date_range)
    source_rows = _stats_rows(team, WebStatsBreakdown.INITIAL_REFERRING_DOMAIN, compare, date_range)

    if persist:
        WebAnalyticsDigestSnapshot.objects.for_team(team.pk).bulk_create(
            [
                WebAnalyticsDigestSnapshot(
                    team_id=team.pk,
                    period_start=current.date_from(),
                    period_end=current.date_to(),
                    anchor=anchor,
                    overview={item.key: item.value for item in overview.results},
                    top_pages=_visitors_by_breakdown(page_rows),
                    top_sources=_visitors_by_breakdown(source_rows),
                )
            ],
            update_conflicts=True,
            unique_fields=["team_id", "period_end"],
            update_fields=["period_start", "anchor", "overview", "top_pages", "top_sources"],
        )

    items = overview.results
    page_rows = page_rows[:SECTION_ROWS]
    source_rows = source_rows[:SECTION_ROWS]
    if last_week is not None:
        items = [item.model_copy(update={"previous": last_week.overview.get(item.key)}) for item in items]
        page_rows = _with_previous(page_rows, last_week.top_pages)
        source_rows = _with_previous(source_rows, last_week.top_sources)

    return weekly_digest.assemble_team_digest(
        team,
        weekly_digest.overview_from_items(
            team, items, date_from=overview.dateFrom, date_to=overview.dateTo, compare=True
        ),
        top_pages=weekly_digest.top_pages_from_rows(page_rows),
        top_sources=weekly_digest.top_sources_from_rows(source_rows),
        goals=weekly_digest.get_goals_for_team(team, date_range=date_range, bypass_warehouse_access_control=True),
        days=days,
        probe_sessions=False,
    )


def delete_expired_snapshots(now: datetime | None = None) -> int:
    cutoff = (now or timezone.now()) - SNAPSHOT_RETENTION
    deleted, _ = WebAnalyticsDigestSnapshot.objects.unscoped().filter(period_end__lt=cutoff).delete()
    return deleted
