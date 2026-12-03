import uuid
from typing import TYPE_CHECKING, Any

import structlog

from posthog.dataclasses import frozen
from posthog.job_owners import JobOwners
from posthog.models.health_issue import HealthIssue
from posthog.temporal.health_checks.detectors import HealthExecutionPolicy
from posthog.temporal.health_checks.framework import AlertContent, HealthCheck, Remediation
from posthog.temporal.health_checks.models import HealthCheckResult

from products.warehouse_sources.backend.facade.api import webhook_issues
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.types import WebhookIssue

if TYPE_CHECKING:
    from products.warehouse_sources.backend.facade.source_management import ExternalWebhookInfo

logger = structlog.get_logger(__name__)

_MAX_LISTED = 20
DELIVERIES_DROPPED = "deliveries_dropped"
DELIVERIES_STOPPED = "deliveries_stopped"
ENDPOINT_MISSING = "endpoint_missing"
ENDPOINT_DISABLED = "endpoint_disabled"
# Not NOT_REGISTERED: without an enabled webhook, the tables poll the API and keep updating.
_DROPPING_ISSUES = (WebhookIssue.MISSING_INPUTS, WebhookIssue.NOT_ROUTED)


@frozen
class SubscriptionGap:
    affected_schemas: list[str]
    missing_events: set[str]


@frozen
class DroppedDeliveries:
    schemas: list[str]
    reasons: set[str]


@frozen
class StoppedDeliveries:
    schemas: list[str]
    reason: str


@frozen
class WebhookSchemaRow:
    """An active webhook-sync schema, with the fields `webhook_issues` reads."""

    id: uuid.UUID
    team_id: int
    name: str
    source_id: uuid.UUID
    never_loaded: bool
    sync_type: str = ExternalDataSchema.SyncType.WEBHOOK
    should_sync: bool = True
    deleted: bool = False


class WebhookSubscriptionStaleCheck(HealthCheck):
    """Flag a webhook source whose tables silently get no webhook data.

    A webhook endpoint created before its source's resource-to-event map grew keeps its original,
    narrower ``enabled_events`` forever, because the reconcile that would widen it only runs when a
    user edits a schema. A table added later never receives a delivery and freezes at the
    source-creation date, with no error anywhere. This check flags a webhook-synced schema that has
    never landed data and whose own mapped events are entirely absent from the endpoint.

    It also opens two other issues, one per source and problem. `deliveries_dropped`: our webhook
    answers every delivery for a table with a 200 and drops it, because a required input such as the
    signing secret is missing or the table is not routed. `deliveries_stopped`: the webhook is
    enabled on our side, but the provider has no endpoint for it or has disabled the endpoint
    (providers disable an endpoint whose deliveries keep failing, for example on a wrong secret).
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
            setting such as its signing secret is missing, or the endpoint at the provider may be
            deleted or disabled. Open the source (Data pipeline / Data warehouse → Sources), go to the
            Webhook tab, and check that the webhook exists and is enabled at the provider, has every
            setting filled in with the right signing secret, and subscribes to every event it lists as
            missing. If in doubt, delete and recreate the webhook so it picks up the full set. Webhooks
            can't backfill, so after the webhook works again, run a one-time full refresh on the
            affected tables to load the changes they missed.
        """,
        agent="""
            Confirm the gap with `external-data-sources-retrieve` and the source's webhook info, which
            shows the endpoint at the provider and its enabled events against the events the source
            wants. An issue with `missing_events` means the subscription is too narrow. An issue with
            `problem` set to `deliveries_dropped` lists the `dropping_schemas` and the `reasons`:
            `missing_inputs` means a required webhook setting such as the signing secret is empty,
            `not_routed` means the webhook does not route the table's events. An issue with `problem`
            set to `deliveries_stopped` has a `reason`: `endpoint_missing` means the provider has no
            endpoint for our webhook URL, `endpoint_disabled` means the provider disabled it, often
            after deliveries kept failing on a wrong signing secret. Have the user fix or recreate the
            webhook from the Webhook tab (webhook subscriptions can't be changed over the API). Then
            trigger a full refresh on the affected schemas with `external-data-schemas-resync` to
            backfill what webhooks can't redeliver. The issue clears on the next daily run after the
            webhook is fixed.
        """,
    )

    @classmethod
    def render_alert(cls, issue: HealthIssue) -> AlertContent:
        name = issue.payload.get("pipeline_name") or issue.payload.get("source_type", "a webhook source")
        problem = issue.payload.get("problem")
        if problem == DELIVERIES_STOPPED:
            return AlertContent(
                title="Webhook source stopped receiving data",
                summary=f"{name} has a webhook endpoint that the provider deleted or disabled, so its tables stop updating",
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

    def _load_webhook_schemas(self, team_ids: list[int]) -> list[WebhookSchemaRow]:
        rows = ExternalDataSchema.objects.filter(
            team_id__in=team_ids,
            deleted=False,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            source__deleted=False,
        ).values("id", "team_id", "name", "source_id", "table_id", "table__row_count")
        return [
            WebhookSchemaRow(
                id=row["id"],
                team_id=row["team_id"],
                name=row["name"],
                source_id=row["source_id"],
                never_loaded=row["table_id"] is None or row["table__row_count"] == 0,
            )
            for row in rows
        ]

    def _detect_dropped_deliveries(self, schema_rows: list[WebhookSchemaRow]) -> dict[str, DroppedDeliveries]:
        rows_by_team: dict[int, list[WebhookSchemaRow]] = {}
        for row in schema_rows:
            rows_by_team.setdefault(row.team_id, []).append(row)

        names: dict[str, list[str]] = {}
        reasons: dict[str, set[str]] = {}
        for team_id, rows in rows_by_team.items():
            issues = webhook_issues(team_id, rows)
            for row in rows:
                issue = issues.get(row.id)
                if issue is not None and issue in _DROPPING_ISSUES:
                    source_pk = str(row.source_id)
                    names.setdefault(source_pk, []).append(row.name)
                    reasons.setdefault(source_pk, set()).add(issue.value)
        return {
            source_pk: DroppedDeliveries(schemas=schema_names, reasons=reasons[source_pk])
            for source_pk, schema_names in names.items()
        }

    def _read_external_webhook(
        self, source: ExternalDataSource, source_impl: Any, hog_function_id: Any
    ) -> "tuple[Any, ExternalWebhookInfo] | None":
        from products.data_warehouse.backend.logic.external_data_source.webhooks import get_webhook_url

        try:
            inputs = SourceInputsStore.load(source)
            if not inputs:
                return None
            config = source_impl.parse_config(inputs)
            api_version = source_impl.resolve_api_version(source.api_version)
            external = source_impl.get_external_webhook_info(
                config, get_webhook_url(hog_function_id), source.team_id, api_version=api_version
            )
        except Exception as e:
            logger.warning(
                "webhook_subscription_stale: could not read webhook info",
                source_id=str(source.pk),
                error_type=type(e).__name__,
            )
            return None
        # An error means we could not read the endpoint, which says nothing about its state.
        if external is None or external.error:
            return None
        return config, external

    def _subscription_gap(
        self, source_impl: Any, config: Any, external: "ExternalWebhookInfo", schemas: list[WebhookSchemaRow]
    ) -> SubscriptionGap | None:
        enabled = set(external.enabled_events or [])
        if not external.exists or "*" in enabled:
            return None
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
        if not affected_schemas:
            return None
        return SubscriptionGap(affected_schemas=affected_schemas, missing_events=missing_events)

    @staticmethod
    def _stopped_reason(external: "ExternalWebhookInfo") -> str | None:
        if not external.exists:
            return ENDPOINT_MISSING
        if external.status == "disabled":
            return ENDPOINT_DISABLED
        return None

    def _detect_endpoint_problems(
        self, schema_rows: list[WebhookSchemaRow]
    ) -> tuple[dict[str, SubscriptionGap], dict[str, StoppedDeliveries]]:
        from products.cdp.backend.facade.models import HogFunction
        from products.warehouse_sources.backend.facade.source_management import SourceRegistry, WebhookSource

        schemas_by_source: dict[str, list[WebhookSchemaRow]] = {}
        for row in schema_rows:
            schemas_by_source.setdefault(str(row.source_id), []).append(row)
        # One instance per source, so its credentials are decrypted once.
        sources = {
            str(source.pk): source
            for source in ExternalDataSource.objects.filter(pk__in=list(schemas_by_source.keys()))
        }

        gaps: dict[str, SubscriptionGap] = {}
        stopped: dict[str, StoppedDeliveries] = {}
        for source_pk, schemas in schemas_by_source.items():
            source = sources.get(source_pk)
            if source is None:
                continue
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
            never_loaded = [schema for schema in schemas if schema.never_loaded]
            # The endpoint state matters only while our webhook is enabled; without it the tables
            # poll the API instead.
            if hog_function is None or not (never_loaded or hog_function.enabled):
                continue

            read = self._read_external_webhook(source, source_impl, hog_function.id)
            if read is None:
                continue
            config, external = read

            gap = self._subscription_gap(source_impl, config, external, never_loaded)
            if gap is not None:
                gaps[source_pk] = gap
            reason = self._stopped_reason(external) if hog_function.enabled else None
            if reason is not None:
                stopped[source_pk] = StoppedDeliveries(schemas=[schema.name for schema in schemas], reason=reason)

        return gaps, stopped

    def detect(self, team_ids: list[int]) -> dict[int, list[HealthCheckResult]]:
        schema_rows = self._load_webhook_schemas(team_ids)
        if not schema_rows:
            return {}
        gaps, stopped = self._detect_endpoint_problems(schema_rows)
        dropped = self._detect_dropped_deliveries(schema_rows)

        findings: list[tuple[str, dict[str, Any], list[str]]] = [
            (
                source_pk,
                {
                    "affected_schemas": sorted(gap.affected_schemas)[:_MAX_LISTED],
                    "missing_events": sorted(gap.missing_events)[:_MAX_LISTED],
                },
                ["pipeline_type", "pipeline_id"],
            )
            for source_pk, gap in gaps.items()
        ]
        findings += [
            (
                source_pk,
                {
                    "problem": DELIVERIES_DROPPED,
                    "dropping_schemas": sorted(drop.schemas)[:_MAX_LISTED],
                    "reasons": sorted(drop.reasons),
                },
                ["pipeline_type", "pipeline_id", "problem"],
            )
            for source_pk, drop in dropped.items()
        ]
        findings += [
            (
                source_pk,
                {
                    "problem": DELIVERIES_STOPPED,
                    "reason": stop.reason,
                    "stalled_schemas": sorted(stop.schemas)[:_MAX_LISTED],
                },
                ["pipeline_type", "pipeline_id", "problem"],
            )
            for source_pk, stop in stopped.items()
        ]
        if not findings:
            return {}

        sources = {
            str(source["id"]): source
            for source in ExternalDataSource.objects.filter(pk__in={source_pk for source_pk, _, _ in findings}).values(
                "id", "team_id", "prefix", "source_type"
            )
        }
        issues: dict[int, list[HealthCheckResult]] = {}
        for source_pk, details, hash_keys in findings:
            source = sources[source_pk]
            issues.setdefault(source["team_id"], []).append(
                HealthCheckResult(
                    severity=HealthIssue.Severity.WARNING,
                    payload={
                        "pipeline_type": "external_data_webhook",
                        "pipeline_id": source_pk,
                        "pipeline_name": source["prefix"] or source["source_type"],
                        "source_type": source["source_type"],
                        **details,
                    },
                    hash_keys=hash_keys,
                )
            )
        return issues
