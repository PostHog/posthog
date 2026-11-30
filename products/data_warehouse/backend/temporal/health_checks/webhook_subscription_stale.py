from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Q
from django.utils import timezone

import structlog

from posthog.job_owners import JobOwners
from posthog.models.health_issue import HealthIssue
from posthog.temporal.health_checks.detectors import HealthExecutionPolicy
from posthog.temporal.health_checks.framework import AlertContent, HealthCheck, Remediation
from posthog.temporal.health_checks.models import HealthCheckResult

from products.warehouse_sources.backend.facade.models import ExternalDataJob, ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore

logger = structlog.get_logger(__name__)

_MAX_LISTED = 20
DELIVERIES_STOPPED = "deliveries_stopped"
# How long a webhook source can go without a delivery, while a polled table on it still loads new
# rows, before we call the webhook broken rather than quiet.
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


@dataclass(frozen=True, slots=True)
class SubscriptionGap:
    source: ExternalDataSource
    affected_schemas: list[str]
    missing_events: set[str]


@dataclass(frozen=True, slots=True)
class WebhookTable:
    schema_id: str
    name: str
    created_at: datetime
    has_rows: bool
    reportable: bool
    sync_interval: timedelta | None


@dataclass(frozen=True, slots=True)
class SyncRun:
    schema_id: str
    created_at: datetime
    rows_synced: int
    snapshot: Mapping[str, Any]


class DeliveryStall:
    """Decides from completed sync runs whether a source's webhook stopped delivering."""

    @staticmethod
    def is_routine_run(snapshot: Mapping[str, Any]) -> bool:
        # A first import, a reset or a scheduled full refresh reads every row from the API, so the
        # rows it loads say nothing about new activity or about webhook deliveries.
        config = snapshot.get("sync_type_config") or {}
        return (
            snapshot.get("initial_sync_complete") is True
            and not config.get("reset_pipeline")
            and not snapshot.get("scheduled_full_refresh")
        )

    @classmethod
    def is_polled_activity(cls, run: SyncRun) -> bool:
        config = run.snapshot.get("sync_type_config") or {}
        return (
            run.rows_synced > 0
            and run.snapshot.get("sync_type") in _POLLED_ACTIVITY_SYNC_TYPES
            and not config.get("incremental_field_lookback_seconds")
            and cls.is_routine_run(run.snapshot)
        )

    @staticmethod
    def window(tables: Iterable[WebhookTable]) -> timedelta:
        # A table that syncs weekly or monthly takes in its deliveries only that often.
        return max([DELIVERY_GAP, *(2 * table.sync_interval for table in tables if table.sync_interval)])

    @classmethod
    def stalled_tables(
        cls,
        tables: list[WebhookTable],
        webhook_runs: list[SyncRun],
        polled_activity: list[datetime],
        now: datetime,
    ) -> list[str]:
        window_start = now - cls.window(tables)
        runs_in_window = [run for run in webhook_runs if run.created_at >= window_start]

        if any(_WEBHOOK_FALLBACK_KEY in run.snapshot for run in runs_in_window):
            # No enabled webhook, so the runs poll the API and the tables keep updating.
            return []
        if any(run.rows_synced > 0 and cls.is_routine_run(run.snapshot) for run in runs_in_window):
            return []
        if not any(at >= window_start for at in polled_activity):
            return []

        stalled: list[str] = []
        for table in tables:
            if not table.has_rows or not table.reportable or table.created_at > window_start:
                continue
            recent_start = now - max(_MIN_RECENT_RUN, 2 * (table.sync_interval or timedelta(0)))
            if any(run.schema_id == table.schema_id and run.created_at >= recent_start for run in runs_in_window):
                stalled.append(table.name)
        return stalled


class WebhookSubscriptionStaleCheck(HealthCheck):
    """Flag a webhook source whose tables silently get no webhook data.

    A webhook endpoint created before its source's resource-to-event map grew keeps its original,
    narrower ``enabled_events`` forever, because the reconcile that would widen it only runs when a
    user edits a schema. A table added later never receives a delivery and freezes at the
    source-creation date, with no error anywhere. This check flags a webhook-synced schema that has
    never landed data and whose own mapped events are entirely absent from the endpoint.

    It also flags, as a separate issue, a source whose webhook tables loaded rows but got no delivery
    for a week while a polled table on the same source kept loading new rows. That catches a webhook
    that stopped delivering for any reason (a deleted or disabled endpoint, a missing or wrong signing
    secret), not only a narrow subscription.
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
            Some webhook-synced tables on your source get no data from the webhook. Either the webhook
            is subscribed to fewer event types than the tables need, or deliveries stopped arriving
            (the endpoint was deleted or disabled, or its signing secret is missing or wrong). Open the
            source (Data pipeline / Data warehouse → Sources), go to the Webhook tab, and check that the
            webhook exists, has the signing secret set, and subscribes to every event it lists as
            missing. If in doubt, delete and recreate the webhook so it picks up the full set. Webhooks
            can't backfill, so after the webhook works again, run a one-time full refresh on the
            affected tables to load the changes they missed.
        """,
        agent="""
            Confirm the gap with `external-data-sources-retrieve` and the source's webhook info, which
            lists the endpoint's enabled events against the events the source wants. An issue with
            `missing_events` means the subscription is too narrow. An issue with `problem` set to
            `deliveries_stopped` means the `stalled_schemas` got no delivery for a week while a polled
            table on the source kept loading new rows, so check that the endpoint exists, is enabled,
            and has its signing secret set. Have the user fix or recreate the webhook from the Webhook
            tab (webhook subscriptions can't be changed over the API). Then trigger a full refresh on
            the affected schemas with `external-data-schemas-resync` to backfill what webhooks can't
            redeliver. A full refresh alone does not clear the issue: it clears once a webhook delivery
            lands and the schema syncs it.
        """,
    )

    @classmethod
    def render_alert(cls, issue: HealthIssue) -> AlertContent:
        name = issue.payload.get("pipeline_name") or issue.payload.get("source_type", "a webhook source")
        if issue.payload.get("problem") == DELIVERIES_STOPPED:
            return AlertContent(
                title="Webhook source stopped receiving data",
                summary=f"{name} has webhook tables that have received no data for over a week",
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
                gaps[source_pk] = SubscriptionGap(source, affected_schemas, missing_events)

        return gaps

    def _detect_stalled_deliveries(self, team_ids: list[int]) -> dict[str, list[str]]:
        now = timezone.now()
        tables_by_source: dict[str, list[WebhookTable]] = {}
        for row in ExternalDataSchema.objects.filter(
            team_id__in=team_ids,
            deleted=False,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            source__deleted=False,
        ).values("id", "name", "source_id", "created_at", "status", "sync_frequency_interval", "table__row_count"):
            tables_by_source.setdefault(str(row["source_id"]), []).append(
                WebhookTable(
                    schema_id=str(row["id"]),
                    name=row["name"],
                    created_at=row["created_at"],
                    has_rows=(row["table__row_count"] or 0) > 0,
                    reportable=row["status"] not in _NOT_STALLED_STATUSES,
                    sync_interval=row["sync_frequency_interval"],
                )
            )
        if not tables_by_source:
            return {}

        earliest_start = now - max(DeliveryStall.window(tables) for tables in tables_by_source.values())
        jobs = ExternalDataJob.objects.filter(
            team_id__in=team_ids,
            pipeline_id__in=list(tables_by_source.keys()),
            status=ExternalDataJob.Status.COMPLETED,
            created_at__gte=earliest_start,
        ).values("pipeline_id", "schema_id", "created_at", "rows_synced", "schema_snapshot")

        webhook_schema_ids = {table.schema_id for tables in tables_by_source.values() for table in tables}
        webhook_runs: dict[str, list[SyncRun]] = {}
        polled_activity: dict[str, list[datetime]] = {}
        for job in jobs:
            source_pk = str(job["pipeline_id"])
            run = SyncRun(
                schema_id=str(job["schema_id"]),
                created_at=job["created_at"],
                rows_synced=job["rows_synced"] or 0,
                snapshot=job["schema_snapshot"] or {},
            )
            if run.schema_id in webhook_schema_ids:
                webhook_runs.setdefault(source_pk, []).append(run)
            elif DeliveryStall.is_polled_activity(run):
                polled_activity.setdefault(source_pk, []).append(run.created_at)

        stalled: dict[str, list[str]] = {}
        for source_pk, tables in tables_by_source.items():
            names = DeliveryStall.stalled_tables(
                tables, webhook_runs.get(source_pk, []), polled_activity.get(source_pk, []), now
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

        stalled = self._detect_stalled_deliveries(team_ids)
        if stalled:
            for source in ExternalDataSource.objects.filter(pk__in=list(stalled.keys())).values(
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
                            "problem": DELIVERIES_STOPPED,
                            "stalled_schemas": sorted(stalled[source_pk])[:_MAX_LISTED],
                        },
                        hash_keys=["pipeline_type", "pipeline_id", "problem"],
                    )
                )

        return issues
