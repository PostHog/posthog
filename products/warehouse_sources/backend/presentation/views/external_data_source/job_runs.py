"""Serializers and endpoints for external data jobs."""

from __future__ import annotations

from typing import Any

from django.utils.cache import patch_cache_control

from dateutil import parser
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from opentelemetry import trace
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.utils import action

from products.warehouse_sources.backend.facade.api import list_sink_runs_for_jobs
from products.warehouse_sources.backend.facade.contracts import ExternalDataJobSinkRun
from products.warehouse_sources.backend.facade.models import (
    ExternalDataDestination,
    ExternalDataJob,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.source_config import SourceConfigMapResponse
from products.warehouse_sources.backend.facade.types import ExternalDataSinkRole, ExternalDataSinkRunStatus
from products.warehouse_sources.backend.presentation.views.external_data_schema import (
    SimpleExternalDataSchemaSerializer,
)
from products.warehouse_sources.backend.presentation.views.external_data_source.source_type_resolver import (
    resolve_source_type,
    suggest_source_types,
)
from products.warehouse_sources.backend.presentation.views.public_source_configs import build_source_configs

from . import base

tracer = trace.get_tracer(__name__)


JOBS_DEFAULT_LIMIT = 50
JOBS_MAX_LIMIT = 100


def _parse_jobs_limit(raw: str | None) -> int:
    if raw is None or raw == "":
        return JOBS_DEFAULT_LIMIT
    try:
        limit = int(raw)
    except ValueError:
        raise ValidationError({"limit": f"Must be an integer from 1 to {JOBS_MAX_LIMIT}."})
    if not 1 <= limit <= JOBS_MAX_LIMIT:
        raise ValidationError({"limit": f"Must be an integer from 1 to {JOBS_MAX_LIMIT}."})
    return limit


class WizardResponse(Response):
    def render(self) -> Response:
        with tracer.start_as_current_span("warehouse_sources.wizard.render_response"):
            return super().render()


class ExternalDataJobSinkSerializer(serializers.Serializer):
    destination_id = serializers.CharField(read_only=True, help_text="The destination this sink writes to.")
    destination_name = serializers.CharField(read_only=True, help_text="The destination's name.")
    destination_type = serializers.ChoiceField(
        choices=ExternalDataDestination.Type.choices,
        read_only=True,
        help_text="The destination's type. `PostHogWarehouse` is the PostHog warehouse.",
    )
    role = serializers.ChoiceField(
        choices=ExternalDataSinkRole.choices,
        read_only=True,
        help_text="The shape of the rows the sink receives. `primary` is the table as the source has it.",
    )
    status = serializers.ChoiceField(
        choices=ExternalDataSinkRunStatus.choices,
        read_only=True,
        help_text=(
            "What happened to this sink in the run. `cancelled` means the run ended before this sink "
            "finished: another sink or the source failed it, a billing limit stopped it, or it was cancelled."
        ),
    )
    rows_synced = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Rows this sink loaded, set when the run completes. `null` until then, and on a run that did not complete.",
    )
    latest_error = serializers.CharField(
        read_only=True, allow_null=True, help_text="Why this sink failed the run. `null` unless `status` is `failed`."
    )


class ExternalDataJobSerializers(serializers.ModelSerializer):
    schema = serializers.SerializerMethodField(read_only=True)
    status = serializers.SerializerMethodField(read_only=True)
    cdc_write_mode = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "For CDC syncs with `cdc_table_mode='both'`, distinguishes the two ExternalDataJob "
            "rows produced per sync: `incremental_merge` (consolidated table) vs `scd2_append` "
            "(cdc-only history table). `null` for non-CDC syncs. Read from `schema_snapshot`."
        ),
    )
    billable = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Whether the rows synced by this job count toward billing. `false` for system-initiated "
            "runs the customer isn't charged for (e.g. rebuilding a table after an internal issue). "
            "`null` on legacy rows and means billable."
        ),
    )
    destination_ids = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text=(
            "Destinations this run delivered to, snapshotted when it started. Empty on runs that "
            "predate destinations, which wrote to the PostHog warehouse alone. `rows_synced` counts "
            "the rows read from the source once, not once per destination."
        ),
    )
    sinks = serializers.SerializerMethodField(
        read_only=True,
        help_text=(
            "What happened to each destination of the run, one entry per sink. Empty on runs that "
            "did not record their sinks."
        ),
    )

    class Meta:
        model = ExternalDataJob
        fields = [
            "id",
            "created_at",
            "created_by",
            "finished_at",
            "status",
            "schema",
            "rows_synced",
            "latest_error",
            "workflow_run_id",
            "cdc_write_mode",
            "billable",
            "destination_ids",
            "sinks",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "created_by",
            "finished_at",
            "status",
            "schema",
            "rows_synced",
            "latest_error",
            "workflow_run_id",
            "cdc_write_mode",
            "billable",
            "destination_ids",
            "sinks",
        ]

    def get_cdc_write_mode(self, instance: ExternalDataJob) -> str | None:
        return (instance.schema_snapshot or {}).get("cdc_write_mode")

    @extend_schema_field(serializers.CharField())
    def get_status(self, instance: ExternalDataJob) -> str:
        if instance.status == ExternalDataJob.Status.BILLING_LIMIT_REACHED:
            return "Billing limits"

        if instance.status == ExternalDataJob.Status.BILLING_LIMIT_TOO_LOW:
            return "Billing limit too low"

        return instance.status

    @extend_schema_field(ExternalDataJobSinkSerializer(many=True))
    def get_sinks(self, instance: ExternalDataJob) -> list[dict[str, Any]]:
        # Read in one query for the whole page by the view. A caller that passes none shows no sinks.
        sink_runs: dict[str, list[ExternalDataJobSinkRun]] = self.context.get("sink_runs_by_job", {})
        return list(ExternalDataJobSinkSerializer(sink_runs.get(str(instance.id), []), many=True).data)

    @extend_schema_field(SimpleExternalDataSchemaSerializer)
    def get_schema(self, instance: ExternalDataJob) -> dict[str, Any]:
        return SimpleExternalDataSchemaSerializer(
            instance.schema, many=False, read_only=True, context=self.context
        ).data


class ExternalDataSourceJobRunsMixin(base.ExternalDataSourceViewSetBase):
    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="after",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="ISO timestamp — only return jobs created after this date.",
            ),
            OpenApiParameter(
                name="before",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="ISO timestamp — only return jobs created before this date.",
            ),
            OpenApiParameter(
                name="schemas",
                type={"type": "array", "items": {"type": "string"}},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter jobs by table schema names.",
            ),
            OpenApiParameter(
                name="limit",
                type=int,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    f"Maximum number of jobs to return, from 1 to {JOBS_MAX_LIMIT} (default {JOBS_DEFAULT_LIMIT}). "
                    "Jobs are newest first. To get the next page, pass the `created_at` of the last job as `before`."
                ),
            ),
        ],
        responses=ExternalDataJobSerializers(many=True),
    )
    @action(methods=["GET"], detail=True, pagination_class=None)
    def jobs(self, request: Request, *arg: Any, **kwargs: Any):
        instance: ExternalDataSource = self.get_object()
        after = request.query_params.get("after", None)
        before = request.query_params.get("before", None)
        schemas = request.query_params.getlist("schemas")
        limit = _parse_jobs_limit(request.query_params.get("limit"))

        try:
            after_date = parser.parse(after) if after else None
            before_date = parser.parse(before) if before else None
        except (ValueError, OverflowError):
            raise ValidationError("after and before must be ISO 8601 timestamps.")

        # select_related joins the full ExternalDataSchema row; defer its large JSON/text
        # columns so the serializer only pulls the fields SimpleExternalDataSchemaSerializer
        # actually reads (sync_type_config + latest_error can each be sizeable).
        # Non-billable jobs are included on purpose: the UI shows them tagged so a sync the
        # customer wasn't charged for is still visible in the history.
        jobs = (
            instance.jobs.select_related("schema")
            .defer("schema__sync_type_config", "schema__latest_error")
            .order_by("-created_at")
        )

        if schemas:
            jobs = jobs.filter(schema__name__in=schemas)
        if after_date:
            jobs = jobs.filter(created_at__gt=after_date)
        if before_date:
            jobs = jobs.filter(created_at__lt=before_date)

        page = list(jobs[:limit])
        context = {
            **self.get_serializer_context(),
            "sink_runs_by_job": list_sink_runs_for_jobs(instance.team_id, [str(job.id) for job in page]),
        }

        return Response(
            status=status.HTTP_200_OK,
            data=ExternalDataJobSerializers(page, many=True, read_only=True, context=context).data,
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="source_type",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Comma-separated source type(s) to return config for, e.g. 'Postgres' or "
                    "'Postgres,Stripe'. Strongly recommended: the unfiltered response describes every "
                    "supported source and is very large. Omit only to enumerate the available types."
                ),
            )
        ],
        responses={200: SourceConfigMapResponse},
    )
    @action(methods=["GET"], detail=False)
    def wizard(self, request: Request, *arg: Any, **kwargs: Any):
        # The documented-tables catalog is only consumed by the posthog.com docs build (via the
        # public endpoint) — skipping it here cuts ~40% off an already >1 MB response.
        with tracer.start_as_current_span("warehouse_sources.wizard.catalog"):
            configs = build_source_configs(include_tables=False)

        requested = request.query_params.get("source_type")
        if requested:
            resolved: set[str] = set()
            unknown: list[str] = []
            for name in (t.strip() for t in requested.split(",")):
                if not name:
                    continue
                canonical = resolve_source_type(name, configs)
                if canonical is None:
                    unknown.append(name)
                else:
                    resolved.add(canonical)
            if unknown:
                hints = [
                    f"'{name}' (did you mean {', '.join(suggestions)}?)" if suggestions else f"'{name}'"
                    for name, suggestions in ((name, suggest_source_types(name, configs)) for name in sorted(unknown))
                ]
                return Response(
                    status=status.HTTP_400_BAD_REQUEST,
                    data={
                        "message": f"Unknown source_type(s): {', '.join(hints)}. "
                        "Omit source_type to list every available type."
                    },
                )
            configs = {st: config for st, config in configs.items() if st in resolved}

        response = WizardResponse(status=status.HTTP_200_OK, data=configs)
        # The catalog is deploy-static and identical for every user (no team/user input), so let the
        # browser reuse it across navigations instead of re-downloading and re-parsing several hundred
        # KB on each visit to the new-source page. `private` because the route is auth-gated; a new
        # source ships at most once per deploy, so a short freshness window is safe.
        patch_cache_control(response, private=True, max_age=600)
        return response
