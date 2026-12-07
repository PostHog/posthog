from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from django.core.cache import cache
from django.db.models import Count, Q, QuerySet, Sum
from django.utils import timezone

from posthog.hogql import ast
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.models import Team

from products.signals.backend.enums import SignalSourceProduct, SignalSourceType
from products.signals.backend.models import SignalReport, SignalScoutRun, SignalSpend
from products.signals.backend.ranking.inventory import BORN_VISIBLE_STATUSES
from products.signals.backend.signal_metadata import EMBEDDING_MODEL, _deduped_signals_subquery, _signals_query_context


@frozen
class SpendAmount:
    total_spend: float | None
    incomplete: bool


@frozen
class ScoutSpend:
    skill_name: str
    spend: SpendAmount
    average_spend: float | None


@frozen
class SpendOverview:
    period_start: datetime
    period_end: datetime
    scouts: list[ScoutSpend]
    scout_spend: SpendAmount
    implementation_spend: SpendAmount
    report_count: int


@frozen
class SourceSpend:
    source_product: str
    source_type: str
    signal_count: int
    spend: SpendAmount


@frozen
class ReportSpend:
    generation: SpendAmount
    implementation: SpendAmount
    shared_scout_runs: SpendAmount
    scout_authored: bool


class SpendReporting:
    def __init__(self, team: Team) -> None:
        self.team = team
        self.team_id = self.team.id

    def _amount(self, receipts: QuerySet[SignalSpend]) -> SpendAmount:
        totals = receipts.aggregate(
            total=Sum("spend"),
            incomplete=Count("id", filter=Q(accounting_failed=True) | Q(finalized_at__isnull=True)),
        )
        return SpendAmount(
            total_spend=float(totals["total"]) if totals["total"] is not None else None,
            incomplete=bool(totals["incomplete"]),
        )

    def _scouts(self, team: Team) -> SpendOverview:
        end = timezone.now()
        start = end - timedelta(days=30)
        runs = (
            SignalScoutRun.objects.for_team(team.id)
            .filter(created_at__gte=start, created_at__lt=end)
            .exclude(metadata__has_key="scout_trial")
        )
        run_counts = dict(runs.values("skill_name").annotate(count=Count("id")).values_list("skill_name", "count"))
        receipts = SignalSpend.objects.for_team(team.id).filter(
            kind=SignalSpend.Kind.SCOUT_RUN, scout_run_id__in=runs.values("id")
        )
        totals = list(
            receipts.values("scout_run__skill_name").annotate(
                total=Sum("spend"),
                tracked=Count("scout_run_id", distinct=True),
                incomplete=Count("id", filter=Q(accounting_failed=True) | Q(finalized_at__isnull=True)),
            )
        )
        by_skill = {
            row["scout_run__skill_name"]: SpendAmount(
                total_spend=float(row["total"]),
                incomplete=bool(row["incomplete"]) or row["tracked"] < run_counts[row["scout_run__skill_name"]],
            )
            for row in totals
        }
        average_by_skill = {row["scout_run__skill_name"]: float(row["total"] / row["tracked"]) for row in totals}
        scouts = [
            ScoutSpend(
                skill_name=name,
                spend=by_skill.get(name, SpendAmount(total_spend=None, incomplete=False)),
                average_spend=average_by_skill.get(name),
            )
            for name in sorted(run_counts)
        ]
        total_spend = float(sum(row["total"] for row in totals)) if totals else None
        implementation = self._implementation(team, start, end)
        return SpendOverview(
            period_start=start,
            period_end=end,
            scouts=scouts,
            scout_spend=SpendAmount(
                total_spend=total_spend if run_counts else 0,
                incomplete=any(scout.spend.incomplete or scout.spend.total_spend is None for scout in scouts),
            ),
            # An implementation task writes its receipt when it starts, so no receipts means no tasks ran.
            implementation_spend=SpendAmount(
                total_spend=implementation.total_spend or 0, incomplete=implementation.incomplete
            ),
            report_count=self._report_count(team, start, end),
        )

    def _implementation(self, team: Team, start: datetime, end: datetime) -> SpendAmount:
        return self._amount(
            SignalSpend.objects.for_team(team.id).filter(
                kind__in=[
                    SignalSpend.Kind.REVIEWER_TRIGGERED_IMPLEMENTATION,
                    SignalSpend.Kind.SCOUT_TRIGGERED_IMPLEMENTATION,
                ],
                created_at__gte=start,
                created_at__lt=end,
            )
        )

    def _report_count(self, team: Team, start: datetime, end: datetime) -> int:
        # Spend receipts are stored on the canonical project, so the count has to cover its environments too.
        # The team ids are resolved first because a join on the parent team keeps Postgres off the
        # (team, status, promoted_at) index, which also needs the positive status list.
        team_ids = list(Team.objects.filter(Q(id=team.id) | Q(parent_team_id=team.id)).values_list("id", flat=True))
        return (
            SignalReport.objects.filter(team_id__in=team_ids, status__in=BORN_VISIBLE_STATUSES)
            .filter(
                Q(promoted_at__gte=start, promoted_at__lt=end)
                | Q(promoted_at__isnull=True, created_at__gte=start, created_at__lt=end)
            )
            .count()
        )

    def scouts(self) -> SpendOverview:
        team = self.team.parent_team or self.team
        return cast(
            SpendOverview,
            cache.get_or_set(f"signals:usage:scouts:v2:{team.id}", lambda: self._scouts(team), timeout=60),
        )

    def _sources(self) -> list[SourceSpend]:
        tag_queries(product=Product.SIGNALS, feature=Feature.QUERY)
        # Signal timestamps do not change when spend metadata is republished, so this bounds all
        # versions of a signal without losing its latest receipt or counting it more than once.
        query = f"""
            SELECT
                JSONExtractString(metadata, 'source_product') AS source_product,
                JSONExtractString(metadata, 'source_type') AS source_type,
                count() AS signal_count,
                countIf(isNotNull(toFloat64OrNull(JSONExtractRaw(metadata, 'total_spend')))) AS tracked_count,
                sum(toFloat64OrNull(JSONExtractRaw(metadata, 'total_spend'))) AS total_spend,
                countIf(length(JSONExtractArrayRaw(metadata, 'spend_accounting_failed_stages')) > 0) AS failed_count
            FROM ({_deduped_signals_subquery(include_content=False, extra_where="timestamp >= {period_start} AND timestamp < {period_end} AND rendering = 'plain'")})
            GROUP BY source_product, source_type
            ORDER BY total_spend DESC, source_product, source_type
            LIMIT {{source_group_limit}}
        """
        end = timezone.now()
        response = execute_hogql_query(
            query=query,
            team=self.team,
            context=_signals_query_context(self.team),
            ch_user=ClickHouseUser.SIGNALS,
            workload=Workload.ONLINE,
            query_type="SignalsSourceSpend",
            placeholders={
                "model_name": ast.Constant(value=EMBEDDING_MODEL.value),
                "period_start": ast.Constant(value=end - timedelta(days=30)),
                "period_end": ast.Constant(value=end),
                "source_group_limit": ast.Constant(value=len(SignalSourceProduct) * len(SignalSourceType)),
            },
        )
        return [
            SourceSpend(
                source_product=product,
                source_type=source_type,
                signal_count=count,
                spend=SpendAmount(
                    total_spend=float(total) if tracked else None, incomplete=tracked < count or failed > 0
                ),
            )
            for product, source_type, count, tracked, total, failed in response.results or []
        ]

    def sources(self) -> list[SourceSpend]:
        return cast(
            list[SourceSpend], cache.get_or_set(f"signals:usage:sources:v1:{self.team_id}", self._sources, timeout=60)
        )

    def report(self, report: SignalReport) -> ReportSpend:
        # Task polling stops after completion, so caching here could leave the final amount stale.
        tag_queries(product=Product.SIGNALS, feature=Feature.QUERY)
        query = f"""
            SELECT groupArray(document_id)
            FROM ({_deduped_signals_subquery(include_content=False, candidate_document_filter="JSONExtractString(metadata, 'report_id') = {report_id}")})
            WHERE JSONExtractString(metadata, 'report_id') = {{report_id}}
        """
        response = execute_hogql_query(
            query=query,
            team=self.team,
            context=_signals_query_context(self.team),
            ch_user=ClickHouseUser.SIGNALS,
            workload=Workload.ONLINE,
            query_type="SignalsReportSpend",
            placeholders={
                "model_name": ast.Constant(value=EMBEDDING_MODEL.value),
                "report_id": ast.Constant(value=str(report.id)),
            },
        )
        signal_ids = {UUID(signal_id) for row in response.results or [] for signal_id in row[0]}
        if report.triggering_signal_id:
            signal_ids.add(report.triggering_signal_id)
        if report.pending_triggering_signal_id:
            signal_ids.add(report.pending_triggering_signal_id)
        receipts = SignalSpend.objects.for_team(self.team_id).filter(kind__isnull=False)
        shared_run_ids = list(
            SignalScoutRun.objects.for_team(self.team_id)
            .filter(emitted_report_ids__contains=[str(report.id)])
            .exclude(metadata__has_key="scout_trial")
            .values_list("id", flat=True)
        )
        return ReportSpend(
            generation=self._amount(receipts.filter(signal_id__in=signal_ids)),
            implementation=self._amount(receipts.filter(report_id=report.id)),
            shared_scout_runs=self._amount(receipts.filter(scout_run_id__in=shared_run_ids)),
            scout_authored=bool(shared_run_ids),
        )
