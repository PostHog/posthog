from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

import structlog

from posthog.job_owners import JobOwners
from posthog.models.health_issue import HealthIssue
from posthog.temporal.health_checks.detectors import HealthExecutionPolicy
from posthog.temporal.health_checks.framework import AlertContent, HealthCheck, Remediation
from posthog.temporal.health_checks.models import HealthCheckResult

from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore

logger = structlog.get_logger(__name__)

_MAX_LISTED = 20
# How long every webhook table on a source can go without a landed delivery, while a polled table on
# the same source still loads rows, before we call the webhook broken rather than quiet.
DELIVERY_GAP = timedelta(days=7)
_NOT_STALLED_STATUSES = (
    ExternalDataSchema.Status.FAILED,
    ExternalDataSchema.Status.PAUSED,
    ExternalDataSchema.Status.BILLING_LIMIT_REACHED,
    ExternalDataSchema.Status.BILLING_LIMIT_TOO_LOW,
)


class WebhookSubscriptionStaleCheck(HealthCheck):
    """Flag a webhook source that silently receives nothing because its provider endpoint is
    subscribed to too narrow a set of events.

    A webhook endpoint created before its source's resource-to-event map grew keeps its original,
    narrower ``enabled_events`` forever, because the reconcile that would widen it only runs when a
    user edits a schema. A table added later never receives a delivery and freezes at the
    source-creation date, with no error anywhere. This check flags a webhook-synced schema that has
    never landed data and whose own mapped events are entirely absent from the endpoint.

    It also flags a source whose webhook tables loaded rows in the first import but have landed no
    delivery since, while a polled table on the same source still loads new rows. That catches a
    webhook that stopped delivering for any reason (a deleted or disabled endpoint, a missing or
    wrong signing secret), not only a narrow subscription.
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
            lists the endpoint's enabled events against the events the source wants. `missing_events`
            in the payload means the subscription is too narrow; `stalled_schemas` means the tables
            got no delivery for a week while a polled table on the source kept syncing, so check that
            the endpoint exists, is enabled, and has its signing secret set. Have the user fix or
            recreate the webhook from the Webhook tab (webhook subscriptions can't be changed over the
            API). Then trigger a full refresh on the affected schemas with
            `external-data-schemas-resync` to backfill what webhooks can't redeliver. The check clears
            once a delivery lands and the schema syncs.
        """,
    )

    @classmethod
    def render_alert(cls, issue: HealthIssue) -> AlertContent:
        name = issue.payload.get("pipeline_name") or issue.payload.get("source_type", "a webhook source")
        if not issue.payload.get("missing_events") and issue.payload.get("stalled_schemas"):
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

    def detect(self, team_ids: list[int]) -> dict[int, list[HealthCheckResult]]:
        subscription_gaps = self._detect_subscription_gaps(team_ids)
        stalled = self._detect_stalled_deliveries(team_ids)

        issues: dict[int, list[HealthCheckResult]] = {}
        for source_pk in sorted(subscription_gaps.keys() | stalled.keys()):
            source = (subscription_gaps.get(source_pk) or stalled[source_pk])[0]
            _, affected_schemas, missing_events = subscription_gaps.get(source_pk, (source, [], set()))
            _, stalled_schemas = stalled.get(source_pk, (source, []))
            payload: dict = {
                "pipeline_type": "external_data_webhook",
                "pipeline_id": source_pk,
                "pipeline_name": source.prefix or source.source_type,
                "source_type": source.source_type,
                "affected_schemas": sorted(affected_schemas)[:_MAX_LISTED],
                "missing_events": sorted(missing_events)[:_MAX_LISTED],
            }
            if stalled_schemas:
                payload["stalled_schemas"] = sorted(stalled_schemas)[:_MAX_LISTED]
            issues.setdefault(source.team_id, []).append(
                HealthCheckResult(
                    severity=HealthIssue.Severity.WARNING,
                    payload=payload,
                    hash_keys=["pipeline_type", "pipeline_id"],
                )
            )

        return issues

    def _detect_stalled_deliveries(self, team_ids: list[int]) -> dict[str, tuple[ExternalDataSource, list[str]]]:
        # A webhook run only moves `last_synced_at` when it loads rows, so it marks the last landed delivery.
        cutoff = timezone.now() - DELIVERY_GAP
        webhook_schemas = ExternalDataSchema.objects.filter(
            team_id__in=team_ids,
            deleted=False,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            source__deleted=False,
        ).select_related("source", "table")

        schemas_by_source: dict[str, list[ExternalDataSchema]] = {}
        for schema in webhook_schemas:
            schemas_by_source.setdefault(str(schema.source_id), []).append(schema)

        candidates: dict[str, tuple[ExternalDataSource, list[str]]] = {}
        for source_pk, schemas in schemas_by_source.items():
            if any(schema.last_synced_at is not None and schema.last_synced_at >= cutoff for schema in schemas):
                continue
            # Zero-row tables are the subscription branch's job, and failed or paused ones are
            # already reported elsewhere.
            stalled = [
                schema.name
                for schema in schemas
                if schema.table is not None
                and (schema.table.row_count or 0) > 0
                and schema.status not in _NOT_STALLED_STATUSES
            ]
            if stalled:
                candidates[source_pk] = (schemas[0].source, stalled)

        if not candidates:
            return {}

        # Without a polled table that still loads rows, a quiet vendor account looks the same as a
        # broken webhook, so only flag sources where something else proves there is activity.
        active_sources = {
            str(source_id)
            for source_id in ExternalDataSchema.objects.filter(
                source_id__in=list(candidates.keys()),
                deleted=False,
                should_sync=True,
                last_synced_at__gte=cutoff,
            )
            .exclude(sync_type=ExternalDataSchema.SyncType.WEBHOOK)
            .values_list("source_id", flat=True)
        }
        return {source_pk: value for source_pk, value in candidates.items() if source_pk in active_sources}

    def _detect_subscription_gaps(
        self, team_ids: list[int]
    ) -> dict[str, tuple[ExternalDataSource, list[str], set[str]]]:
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

        gaps: dict[str, tuple[ExternalDataSource, list[str], set[str]]] = {}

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
                gaps[source_pk] = (source, affected_schemas, missing_events)

        return gaps
