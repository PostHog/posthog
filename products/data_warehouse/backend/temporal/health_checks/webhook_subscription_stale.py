import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Count, Max, Q
from django.db.models.fields.json import KT
from django.db.models.functions import TruncDay
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.job_owners import JobOwners
from posthog.models.health_issue import HealthIssue
from posthog.temporal.health_checks.detectors import HealthExecutionPolicy
from posthog.temporal.health_checks.framework import AlertContent, HealthCheck, Remediation
from posthog.temporal.health_checks.models import HealthCheckResult

from products.warehouse_sources.backend.facade.api import webhook_issues
from products.warehouse_sources.backend.facade.models import ExternalDataJob, ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.types import WebhookIssue

logger = structlog.get_logger(__name__)

_MAX_LISTED = 20
_DAY = timedelta(days=1)
DELIVERIES_STOPPED = "deliveries_stopped"
DELIVERIES_DROPPED = "deliveries_dropped"
# How long a webhook source can go without a delivery before we call the webhook broken rather than quiet.
DELIVERY_GAP = timedelta(days=7)
# A webhook table with no run this recent has a stalled schedule, which is reported elsewhere.
_MIN_RECENT_RUN = timedelta(days=1)
_NOT_STALLED_STATUSES = (
    ExternalDataSchema.Status.FAILED,
    ExternalDataSchema.Status.PAUSED,
    ExternalDataSchema.Status.BILLING_LIMIT_REACHED,
    ExternalDataSchema.Status.BILLING_LIMIT_TOO_LOW,
)
_POLLED_ACTIVITY_SYNC_TYPES = (ExternalDataSchema.SyncType.INCREMENTAL, ExternalDataSchema.SyncType.APPEND)
# Mirrors `WEBHOOK_FALLBACK_SNAPSHOT_KEY` in warehouse_sources: a webhook run adds it to its job's
# `schema_snapshot` when it polled the API because the source has no enabled webhook.
_WEBHOOK_FALLBACK_KEY = "webhook_fallback"
# Not NOT_REGISTERED: without an enabled webhook, the tables poll the API and keep updating.
_DROPPING_ISSUES = (WebhookIssue.MISSING_INPUTS, WebhookIssue.NOT_ROUTED)


@frozen
class SubscriptionGap:
    source: ExternalDataSource
    affected_schemas: list[str]
    missing_events: set[str]


@frozen
class DroppedDeliveries:
    schemas: list[str]
    reasons: set[str]


@frozen
class WebhookSchemaRow:
    """An active webhook-sync schema, with the fields `webhook_issues` reads."""

    id: uuid.UUID
    team_id: int
    name: str
    source_id: uuid.UUID
    created_at: datetime
    status: str | None
    sync_frequency_interval: timedelta | None
    row_count: int | None
    sync_type: str = ExternalDataSchema.SyncType.WEBHOOK
    should_sync: bool = True
    deleted: bool = False


@frozen
class WebhookTable:
    schema_id: str
    name: str
    created_at: datetime
    has_rows: bool
    reportable: bool
    sync_interval: timedelta | None


class DeliveryStall:
    """Decides whether a source's webhook stopped delivering, from what its sync runs show."""

    # Earlier windows that must each have a delivery, so a resource that rarely changes is not reported.
    HISTORY_WINDOWS = 3

    @staticmethod
    def window(tables: Iterable[WebhookTable]) -> timedelta:
        # A table that syncs weekly or monthly takes in its deliveries only that often.
        return max([DELIVERY_GAP, *(2 * table.sync_interval for table in tables if table.sync_interval)])

    @classmethod
    def lookback(cls, tables: Iterable[WebhookTable]) -> timedelta:
        return (cls.HISTORY_WINDOWS + 1) * cls.window(tables)

    @classmethod
    def stalled_tables(
        cls,
        tables: list[WebhookTable],
        delivery_days: Iterable[datetime],
        latest_runs: Mapping[str, datetime],
        polled_fallback: bool,
        polled_cursor_advanced: bool,
        now: datetime,
    ) -> list[str]:
        """`delivery_days` are the day starts on which a routine webhook run loaded rows."""
        # A fallback poll means no webhook is enabled and the tables keep updating from the API. A
        # polled cursor that did not move means the whole account was quiet.
        if polled_fallback or not polled_cursor_advanced:
            return []
        window = cls.window(tables)
        window_start = now - window
        days = list(delivery_days)

        def delivered_between(start: datetime, end: datetime) -> bool:
            return any(day + _DAY > start and day < end for day in days)

        if delivered_between(window_start, now):
            return []
        for earlier in range(1, cls.HISTORY_WINDOWS + 1):
            if not delivered_between(now - (earlier + 1) * window, now - earlier * window):
                return []

        stalled: list[str] = []
        for table in tables:
            if not table.has_rows or not table.reportable or table.created_at > window_start:
                continue
            recent_start = now - max(_MIN_RECENT_RUN, 2 * (table.sync_interval or timedelta(0)))
            latest = latest_runs.get(table.schema_id)
            if latest is not None and latest >= recent_start:
                stalled.append(table.name)
        return stalled


class WebhookSubscriptionStaleCheck(HealthCheck):
    """Flag a webhook source whose tables silently get no webhook data.

    A webhook endpoint created before its source's resource-to-event map grew keeps its original,
    narrower ``enabled_events`` forever, because the reconcile that would widen it only runs when a
    user edits a schema. A table added later never receives a delivery and freezes at the
    source-creation date, with no error anywhere. This check flags a webhook-synced schema that has
    never landed data and whose own mapped events are entirely absent from the endpoint.

    It also opens two other issues. `deliveries_dropped`: the webhook answers every delivery for a
    table with a 200 and drops it, because a required input such as the signing secret is missing or
    the table is not routed. `deliveries_stopped`: a source that used to get a delivery in every
    window got none in the last one, while a polled table's cursor kept moving. That catches an
    endpoint that was deleted or disabled at the vendor, or that has a wrong signing secret.
    """

    name = "webhook_subscription_stale"
    kind = "webhook_subscription_stale"
    owner = JobOwners.TEAM_DATA_STACK
    policy = HealthExecutionPolicy(batch_size=50, max_concurrent=3)
    schedule = "45 7 * * *"
    active_since_days = 30
    access_controlled_resource = "external_data_source"
    remediation = Remediation(
        human="""
            Some webhook-synced tables on your source get no data from the webhook. The webhook may
            be subscribed to fewer event types than the tables need, it may drop deliveries because a
            setting such as its signing secret is missing, or deliveries may have stopped arriving
            (the endpoint was deleted or disabled, or its signing secret is wrong). Open the source
            (Data pipeline / Data warehouse → Sources), go to the Webhook tab, and check that the
            webhook exists, has every setting filled in, and subscribes to every event it lists as
            missing. If in doubt, delete and recreate the webhook so it picks up the full set. Webhooks
            can't backfill, so after the webhook works again, run a one-time full refresh on the
            affected tables to load the changes they missed.
        """,
        agent="""
            Confirm the gap with `external-data-sources-retrieve` and the source's webhook info, which
            lists the endpoint's enabled events against the events the source wants. An issue with
            `missing_events` means the subscription is too narrow. An issue with `problem` set to
            `deliveries_dropped` lists the `dropping_schemas` and the `reasons`: `missing_inputs`
            means a required webhook setting such as the signing secret is empty, `not_routed` means
            the webhook does not route the table's events. An issue with `problem` set to
            `deliveries_stopped` means the `stalled_schemas` got no delivery in the last window,
            although the source got one in every earlier window and a polled table kept loading new
            rows, so check that the endpoint exists at the vendor, is enabled, and has the right
            signing secret. Have the user fix or recreate the webhook from the Webhook tab (webhook
            subscriptions can't be changed over the API). Then trigger a full refresh on the affected
            schemas with `external-data-schemas-resync` to backfill what webhooks can't redeliver. A
            full refresh alone does not clear a `deliveries_stopped` issue: it clears once a webhook
            delivery lands and the schema syncs it.
        """,
    )

    @classmethod
    def render_alert(cls, issue: HealthIssue) -> AlertContent:
        name = issue.payload.get("pipeline_name") or issue.payload.get("source_type", "a webhook source")
        problem = issue.payload.get("problem")
        if problem == DELIVERIES_STOPPED:
            return AlertContent(
                title="Webhook source stopped receiving data",
                summary=f"{name} has webhook tables that stopped receiving data",
                link="/health/pipeline-status",
            )
        if problem == DELIVERIES_DROPPED:
            return AlertContent(
                title="Webhook source drops deliveries",
                summary=f"{name} has a webhook that drops the deliveries for some tables, so they stop updating",
                link="/health/pipeline-status",
            )
        return AlertContent(
            title="Webhook source is missing event subscriptions",
            summary=f"{name} has tables that never receive data because its webhook events are incomplete",
            link="/health/pipeline-status",
        )

    def _detect_subscription_gaps(self, team_ids: list[int]) -> dict[str, SubscriptionGap]:
        from products.cdp.backend.facade.models import HogFunction
        from products.data_warehouse.backend.logic.external_data_source.webhooks import get_webhook_url
        from products.warehouse_sources.backend.facade.source_management import SourceRegistry, WebhookSource

        stale_schemas = (
            ExternalDataSchema.objects.filter(
                team_id__in=team_ids,
                deleted=False,
                should_sync=True,
                sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            )
            .filter(Q(table__isnull=True) | Q(table__row_count=0))
            .select_related("source")
        )

        schemas_by_source: dict[str, list[ExternalDataSchema]] = {}
        sources: dict[str, ExternalDataSource] = {}
        for schema in stale_schemas:
            source = schema.source
            schemas_by_source.setdefault(str(source.pk), []).append(schema)
            sources[str(source.pk)] = source

        gaps: dict[str, SubscriptionGap] = {}

        for source_pk, schemas in schemas_by_source.items():
            source = sources[source_pk]
            try:
                source_impl = SourceRegistry.get_source(source.source_type)
            except Exception:
                continue
            if not isinstance(source_impl, WebhookSource):
                continue

            hog_function = HogFunction.objects.filter(
                team_id=source.team_id,
                type="warehouse_source_webhook",
                inputs__source_id__value=source_pk,
                deleted=False,
            ).first()
            if hog_function is None:
                continue

            webhook_url = get_webhook_url(hog_function.id)
            try:
                inputs = SourceInputsStore.load(source)
                if not inputs:
                    continue
                config = source_impl.parse_config(inputs)
                api_version = source_impl.resolve_api_version(source.api_version)
                external = source_impl.get_external_webhook_info(
                    config, webhook_url, source.team_id, api_version=api_version
                )
            except Exception as e:
                logger.warning(
                    "webhook_subscription_stale: could not read webhook info",
                    source_id=source_pk,
                    error_type=type(e).__name__,
                )
                continue

            if external is None or not external.exists or external.error:
                continue
            enabled = set(external.enabled_events or [])
            if "*" in enabled:
                continue

            affected_schemas: list[str] = []
            missing_events: set[str] = set()
            for schema in schemas:
                try:
                    desired = source_impl.get_desired_webhook_events(config, [schema.name]) or []
                except Exception:
                    continue
                key = source_impl.webhook_mapping_key(schema.name)
                schema_events = [event for event in desired if event == key or event.startswith(f"{key}.")]
                if schema_events and not any(event in enabled for event in schema_events):
                    affected_schemas.append(schema.name)
                    missing_events.update(schema_events)

            if affected_schemas:
                gaps[source_pk] = SubscriptionGap(
                    source=source, affected_schemas=affected_schemas, missing_events=missing_events
                )

        return gaps

    def _load_webhook_schemas(self, team_ids: list[int]) -> list[WebhookSchemaRow]:
        rows = ExternalDataSchema.objects.filter(
            team_id__in=team_ids,
            deleted=False,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            source__deleted=False,
        ).values(
            "id",
            "team_id",
            "name",
            "source_id",
            "created_at",
            "status",
            "sync_frequency_interval",
            "table__row_count",
        )
        return [
            WebhookSchemaRow(
                id=row["id"],
                team_id=row["team_id"],
                name=row["name"],
                source_id=row["source_id"],
                created_at=row["created_at"],
                status=row["status"],
                sync_frequency_interval=row["sync_frequency_interval"],
                row_count=row["table__row_count"],
            )
            for row in rows
        ]

    def _detect_dropped_deliveries(self, schema_rows: list[WebhookSchemaRow]) -> dict[str, DroppedDeliveries]:
        states_by_team: dict[int, list[WebhookSchemaRow]] = {}
        for row in schema_rows:
            states_by_team.setdefault(row.team_id, []).append(row)

        names: dict[str, list[str]] = {}
        reasons: dict[str, set[str]] = {}
        for team_id, states in states_by_team.items():
            issues = webhook_issues(team_id, states)
            for state in states:
                issue = issues.get(state.id)
                if issue is not None and issue in _DROPPING_ISSUES:
                    source_pk = str(state.source_id)
                    names.setdefault(source_pk, []).append(state.name)
                    reasons.setdefault(source_pk, set()).add(issue.value)
        return {
            source_pk: DroppedDeliveries(schemas=schema_names, reasons=reasons[source_pk])
            for source_pk, schema_names in names.items()
        }

    def _detect_stalled_deliveries(
        self, team_ids: list[int], schema_rows: list[WebhookSchemaRow], skip_sources: set[str]
    ) -> dict[str, list[str]]:
        now = timezone.now()
        tables_by_source: dict[str, list[WebhookTable]] = {}
        for row in schema_rows:
            source_pk = str(row.source_id)
            if source_pk in skip_sources:
                continue
            tables_by_source.setdefault(source_pk, []).append(
                WebhookTable(
                    schema_id=str(row.id),
                    name=row.name,
                    created_at=row.created_at,
                    has_rows=(row.row_count or 0) > 0,
                    reportable=row.status not in _NOT_STALLED_STATUSES,
                    sync_interval=row.sync_frequency_interval,
                )
            )
        if not tables_by_source:
            return {}

        windows = {source_pk: DeliveryStall.window(tables) for source_pk, tables in tables_by_source.items()}
        webhook_ids = [table.schema_id for tables in tables_by_source.values() for table in tables]
        jobs = ExternalDataJob.objects.filter(
            team_id__in=team_ids,
            pipeline_id__in=list(tables_by_source.keys()),
            status=ExternalDataJob.Status.COMPLETED,
        ).order_by()
        webhook_jobs = jobs.filter(schema_id__in=webhook_ids)

        # Aggregated in the database, so no job's snapshot is loaded here.
        lookback_start = now - max(DeliveryStall.lookback(tables) for tables in tables_by_source.values())
        delivery_days: dict[str, list[datetime]] = {}
        for source_id, day in (
            # Containment, not a key lookup: a missing key must not turn the condition into NULL.
            webhook_jobs.filter(
                created_at__gte=lookback_start,
                rows_synced__gt=0,
                schema_snapshot__contains={"initial_sync_complete": True},
            )
            .exclude(schema_snapshot__contains={"sync_type_config": {"reset_pipeline": True}})
            .exclude(schema_snapshot__contains={"scheduled_full_refresh": True})
            .exclude(schema_snapshot__has_key=_WEBHOOK_FALLBACK_KEY)
            .annotate(day=TruncDay("created_at"))
            .values_list("pipeline_id", "day")
            .distinct()
        ):
            delivery_days.setdefault(str(source_id), []).append(day)

        latest_runs = {
            str(schema_id): latest
            for schema_id, latest in webhook_jobs.filter(created_at__gte=now - max(windows.values()))
            .values("schema_id")
            .annotate(latest=Max("created_at"))
            .values_list("schema_id", "latest")
        }

        sources_by_window: dict[timedelta, list[str]] = {}
        for source_pk, window in windows.items():
            sources_by_window.setdefault(window, []).append(source_pk)
        fallback_sources: set[str] = set()
        advanced_sources: set[str] = set()
        for window, source_pks in sources_by_window.items():
            window_jobs = jobs.filter(pipeline_id__in=source_pks, created_at__gte=now - window)
            fallback_sources.update(
                str(source_id)
                for source_id in window_jobs.filter(
                    schema_id__in=webhook_ids, schema_snapshot__has_key=_WEBHOOK_FALLBACK_KEY
                )
                .values_list("pipeline_id", flat=True)
                .distinct()
            )
            # Each job snapshots the cursor at its start, so two values in the window mean new rows
            # arrived. A count of loaded rows would also count a boundary row that a poll reads again.
            advanced_sources.update(
                str(source_id)
                for source_id in window_jobs.filter(
                    schema__sync_type__in=_POLLED_ACTIVITY_SYNC_TYPES, schema__deleted=False
                )
                .values("pipeline_id", "schema_id")
                .annotate(
                    cursors=Count(KT("schema_snapshot__sync_type_config__incremental_field_last_value"), distinct=True)
                )
                .filter(cursors__gt=1)
                .values_list("pipeline_id", flat=True)
            )

        stalled: dict[str, list[str]] = {}
        for source_pk, tables in tables_by_source.items():
            names = DeliveryStall.stalled_tables(
                tables,
                delivery_days=delivery_days.get(source_pk, []),
                latest_runs=latest_runs,
                polled_fallback=source_pk in fallback_sources,
                polled_cursor_advanced=source_pk in advanced_sources,
                now=now,
            )
            if names:
                stalled[source_pk] = names
        return stalled

    def detect(self, team_ids: list[int]) -> dict[int, list[HealthCheckResult]]:
        issues: dict[int, list[HealthCheckResult]] = {}

        for source_pk, gap in self._detect_subscription_gaps(team_ids).items():
            issues.setdefault(gap.source.team_id, []).append(
                HealthCheckResult(
                    severity=HealthIssue.Severity.WARNING,
                    payload={
                        "pipeline_type": "external_data_webhook",
                        "pipeline_id": source_pk,
                        "pipeline_name": gap.source.prefix or gap.source.source_type,
                        "source_type": gap.source.source_type,
                        "affected_schemas": sorted(gap.affected_schemas)[:_MAX_LISTED],
                        "missing_events": sorted(gap.missing_events)[:_MAX_LISTED],
                    },
                    hash_keys=["pipeline_type", "pipeline_id"],
                )
            )

        schema_rows = self._load_webhook_schemas(team_ids)
        dropped = self._detect_dropped_deliveries(schema_rows)
        stalled = self._detect_stalled_deliveries(team_ids, schema_rows, skip_sources=set(dropped))
        problems: dict[str, dict[str, Any]] = {
            **{
                source_pk: {
                    "problem": DELIVERIES_DROPPED,
                    "dropping_schemas": sorted(drop.schemas)[:_MAX_LISTED],
                    "reasons": sorted(drop.reasons),
                }
                for source_pk, drop in dropped.items()
            },
            **{
                source_pk: {"problem": DELIVERIES_STOPPED, "stalled_schemas": sorted(names)[:_MAX_LISTED]}
                for source_pk, names in stalled.items()
            },
        }
        if problems:
            for source in ExternalDataSource.objects.filter(pk__in=list(problems.keys())).values(
                "id", "team_id", "prefix", "source_type"
            ):
                source_pk = str(source["id"])
                issues.setdefault(source["team_id"], []).append(
                    HealthCheckResult(
                        severity=HealthIssue.Severity.WARNING,
                        payload={
                            "pipeline_type": "external_data_webhook",
                            "pipeline_id": source_pk,
                            "pipeline_name": source["prefix"] or source["source_type"],
                            "source_type": source["source_type"],
                            **problems[source_pk],
                        },
                        hash_keys=["pipeline_type", "pipeline_id", "problem"],
                    )
                )

        return issues
