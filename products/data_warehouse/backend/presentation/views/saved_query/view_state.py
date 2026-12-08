"""Read-side rendering of a saved query: run state, columns, and the list serializer."""

from datetime import datetime
from typing import Any, cast

from django.db.models import OuterRef, Subquery

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from posthog.schema import DataWarehouseManagedViewsetKind

from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import SerializedField, serialize_fields

from posthog.api.shared import UserBasicSerializer
from posthog.dataclasses import frozen

from products.access_control.backend.presentation.access_control import UserAccessControlSerializerMixin
from products.data_modeling.backend.facade.api import get_incremental_config
from products.data_modeling.backend.facade.models import (
    DataModelingJob,
    DataModelingJobEngine,
    DataWarehouseSavedQuery,
    ViewColumnSource,
    ViewEngineDialect,
    ViewEngineTarget,
)

from . import rendered_node_states, sync_cadence, view_description

# Only these two are still written to the column: MODIFIED on edit, CANCELLED by the cancel action.
# Every other value was last written by the v1 materialization workflow, which no longer exists, so it
# describes a run no current code path could have produced.
STATUSES_STILL_WRITTEN = frozenset({DataWarehouseSavedQuery.Status.MODIFIED, DataWarehouseSavedQuery.Status.CANCELLED})


class SavedQuerySuspensionSerializer(serializers.Serializer):
    at = serializers.DateTimeField(help_text="When materialization was suspended.")
    reason = serializers.CharField(help_text="Error from the materialization run that tripped suspension.")
    job_id = serializers.CharField(help_text="Materialization job that tripped suspension.")


class SavedQueryPlanClampSerializer(serializers.Serializer):
    previous_target_seconds = serializers.IntegerField(
        allow_null=True,
        help_text="The refresh interval, in seconds, this view had before the rewrite. Null when it had none.",
    )
    plan_floor_seconds = serializers.IntegerField(
        help_text="The refresh interval, in seconds, the view was set to: the fastest the organization's plan allowed.",
    )
    at = serializers.DateTimeField(help_text="When the refresh interval was rewritten.")


class SavedQueryScheduleOverrunSerializer(serializers.Serializer):
    interval_seconds = serializers.IntegerField(help_text="The refresh interval, in seconds, of the view's schedule.")
    skipped_refreshes = serializers.IntegerField(
        help_text="How many scheduled refreshes did not run between the view's last two scheduled runs."
    )
    at = serializers.DateTimeField(help_text="When the view's last scheduled run was due.")


SCHEDULE_OVERRUN_HELP_TEXT = (
    "Set when the schedule skipped refreshes between this view's last two scheduled runs because the earlier "
    "run was still going when the next refresh was due. Null once two scheduled runs in a row are on time, "
    "when the last run was due more than a day ago, or when the view's refresh interval has changed since."
)


PLAN_CLAMP_HELP_TEXT = (
    "Set when a scheduled run slowed this view's refresh interval to the fastest one the organization's "
    "plan allows. Saving a different interval clears it. Null when no such rewrite stands."
)


class ViewCapabilitySerializer(serializers.Serializer):
    available = serializers.BooleanField(help_text="Whether the view supports this.")
    reason = serializers.CharField(
        allow_null=True, help_text="Why the view does not support this, written for the user. Null when available."
    )


class ViewEngineCapabilitiesSerializer(serializers.Serializer):
    materialize = ViewCapabilitySerializer(
        source="can_materialize", help_text="Whether the view can be materialized, run or scheduled."
    )
    lineage = ViewCapabilitySerializer(
        source="has_lineage", help_text="Whether the view has lineage and a node in the data modeling DAG."
    )
    referenceable_from_clickhouse = ViewCapabilitySerializer(
        help_text="Whether HogQL queries on ClickHouse can read from this view by name."
    )
    column_source = serializers.ChoiceField(
        choices=ViewColumnSource.choices,
        help_text="Where the view's column types come from: a ClickHouse probe of the query, or the types "
        "the client sends from its last run.",
    )


class ViewEngineSerializer(serializers.Serializer):
    target = serializers.ChoiceField(
        choices=ViewEngineTarget.choices,
        help_text="The engine that runs this view: ClickHouse, hosted Trino, or a direct connection.",
    )
    dialect = serializers.ChoiceField(
        choices=ViewEngineDialect.choices,
        help_text="Whether the view stores HogQL or raw SQL for its engine.",
    )
    connection_id = serializers.CharField(
        allow_null=True, help_text="The direct connection that runs this view. Null for any other engine."
    )
    capabilities = ViewEngineCapabilitiesSerializer(
        source="*", help_text="What the rest of the product can do with this view."
    )


VIEW_ENGINE_HELP_TEXT = "The engine that runs this view, and what the product can do with it."


@frozen
class ServingRun:
    status: str
    last_run_at: datetime
    error: str | None


SERVING_RUN_FIELDS = ("status", "last_run_at", "error")


def serving_run_annotations() -> dict[str, Subquery]:
    return {
        f"serving_run_{field}": Subquery(
            DataModelingJob.objects.filter(saved_query_id=OuterRef("pk"), engine=DataModelingJobEngine.CLICKHOUSE)
            .order_by("-last_run_at")
            .values(field)[:1]
        )
        for field in SERVING_RUN_FIELDS
    }


def _load_serving_run(view: DataWarehouseSavedQuery) -> None:
    run = (
        DataModelingJob.objects.filter(saved_query_id=view.id, engine=DataModelingJobEngine.CLICKHOUSE)
        .order_by("-last_run_at")
        .values(*SERVING_RUN_FIELDS)
        .first()
    )
    for field in SERVING_RUN_FIELDS:
        setattr(view, f"serving_run_{field}", run[field] if run else None)


class DataWarehouseSavedQuerySerializerMixin:
    """Shared methods for DataWarehouseSavedQuery serializers.

    This mixin is intended to be used with serializers.ModelSerializer subclasses.
    """

    def _serving_run(self, view: DataWarehouseSavedQuery) -> ServingRun | None:
        """The newest materialization run that serves this view, or None if it has never run.

        Prefers the prefetched job so a list of views costs one query. Falls back to a lookup for
        the detail route, which has no prefetch.
        """
        if not hasattr(view, "serving_run_status"):
            _load_serving_run(view)
        annotated_run = {field: getattr(view, f"serving_run_{field}") for field in SERVING_RUN_FIELDS}
        return ServingRun(**annotated_run) if annotated_run["status"] is not None else None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_run_at(self, view: DataWarehouseSavedQuery) -> datetime | None:
        run = self._serving_run(view)
        return run.last_run_at if run is not None else None

    @extend_schema_field(serializers.ChoiceField(choices=DataWarehouseSavedQuery.Status.choices, allow_null=True))
    def get_status(self, view: DataWarehouseSavedQuery) -> str | None:
        run = self._serving_run(view)
        if run is None:
            return view.status if view.status in STATUSES_STILL_WRITTEN else None
        # Modified means "edited and not materialized since", which no run can express. A run that
        # happened after the edit answers it, so the column only wins while the edit is the newer fact.
        query_updated_at = view.query_updated_at or view.updated_at
        edited_since_the_run = (
            view.status == DataWarehouseSavedQuery.Status.MODIFIED
            and query_updated_at is not None
            and query_updated_at > run.last_run_at
        )
        return view.status if edited_since_the_run else run.status

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_latest_error(self, view: DataWarehouseSavedQuery) -> str | None:
        run = self._serving_run(view)
        return run.error if run is not None else None

    @extend_schema_field(
        serializers.DictField(
            child=SavedQuerySuspensionSerializer(),
            help_text="Engines this query's materialization is suspended for after repeated failures. "
            "Suspended engines are skipped by scheduled runs until the query is resumed.",
        )
    )
    def get_suspended(self, view: DataWarehouseSavedQuery) -> dict[str, Any]:
        state = rendered_node_states.rendered_node_states(self.root, view).get(str(view.pk))  # type: ignore[attr-defined]
        suspended = state.suspended if state is not None else {}
        return {engine: SavedQuerySuspensionSerializer(marker).data for engine, marker in suspended.items()}

    @extend_schema_field(SavedQueryScheduleOverrunSerializer(allow_null=True, help_text=SCHEDULE_OVERRUN_HELP_TEXT))
    def get_schedule_overrun(self, view: DataWarehouseSavedQuery) -> dict[str, Any] | None:
        overrun = rendered_node_states.rendered_schedule_overruns(self.root, view).get(str(view.pk))  # type: ignore[attr-defined]
        if overrun is None:
            return None
        return SavedQueryScheduleOverrunSerializer(
            {
                "interval_seconds": int(overrun.interval.total_seconds()),
                "skipped_refreshes": overrun.skipped_refreshes,
                "at": overrun.at,
            }
        ).data

    @extend_schema_field(SavedQueryPlanClampSerializer(allow_null=True, help_text=PLAN_CLAMP_HELP_TEXT))
    def get_plan_clamp(self, view: DataWarehouseSavedQuery) -> dict[str, Any] | None:
        state = rendered_node_states.rendered_node_states(self.root, view).get(str(view.pk))  # type: ignore[attr-defined]
        clamp = state.plan_clamp if state is not None else None
        if clamp is None:
            return None
        return SavedQueryPlanClampSerializer(
            {
                "previous_target_seconds": (
                    int(clamp.previous_target.total_seconds()) if clamp.previous_target is not None else None
                ),
                "plan_floor_seconds": int(clamp.plan_floor.total_seconds()),
                "at": clamp.at,
            }
        ).data

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_sync_frequency(self, schema: DataWarehouseSavedQuery):
        return sync_cadence.resolve_sync_frequency(self.root, schema)  # type: ignore[attr-defined]

    @extend_schema_field(serializers.BooleanField())
    def get_is_incremental(self, view: DataWarehouseSavedQuery) -> bool:
        return get_incremental_config(view) is not None

    @extend_schema_field(sync_cadence.SyncFrequencyBoundsSerializer())
    def get_sync_frequency_bounds(self, view: DataWarehouseSavedQuery) -> dict[str, Any]:
        from products.data_modeling.backend.facade.api import saved_query_target_bounds

        if view.managed_viewset is not None:
            return sync_cadence._unbounded_frequency_payload("managed_viewset")

        resolved = saved_query_target_bounds(view.team_id, view.pk)
        if resolved is None:
            return sync_cadence._unbounded_frequency_payload("no_node")
        visible = sync_cadence.visible_blocker_names(resolved, self.user_access_control, team_id=view.team_id)  # type: ignore[attr-defined]
        return sync_cadence._frequency_bounds_payload(resolved, visible)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_managed_viewset_kind(self, view: DataWarehouseSavedQuery) -> DataWarehouseManagedViewsetKind | None:
        return cast(DataWarehouseManagedViewsetKind, view.managed_viewset.kind) if view.managed_viewset else None

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_columns(self, view: DataWarehouseSavedQuery) -> list[SerializedField]:
        # `hogql_fields` rather than `hogql_definition`, which would read the SQL body the list
        # page defers.
        if not cast(serializers.BaseSerializer, self).context.get("include_columns", True):
            return []
        hogql_fields = view.hogql_fields()
        if not hogql_fields:
            return []

        # `hogql_fields` holds concrete `DatabaseField` subclasses only, and `serialize_fields`
        # reads the context database for none of those, so this needs no HogQL database build.
        context = HogQLContext(team_id=self.context["team_id"])  # type: ignore[attr-defined]

        descriptions = view_description.view_annotation_map(view)
        fields = serialize_fields(hogql_fields, context, view.name_chain, table_type="external")
        return [
            SerializedField(
                key=field.name,
                name=field.name,
                type=field.type,
                schema_valid=field.schema_valid,
                fields=field.fields,
                table=field.table,
                chain=field.chain,
                description=descriptions.get(field.name),
            )
            for field in fields
        ]


class DataWarehouseSavedQueryMinimalSerializer(
    DataWarehouseSavedQuerySerializerMixin, UserAccessControlSerializerMixin, serializers.ModelSerializer
):
    """Lightweight serializer for list views - excludes large query field to reduce memory usage."""

    created_by = UserBasicSerializer(read_only=True)
    columns = serializers.SerializerMethodField(read_only=True)
    description = view_description.ViewDescriptionField(
        read_only=True, help_text=view_description.VIEW_DESCRIPTION_HELP_TEXT
    )
    sync_frequency = serializers.SerializerMethodField()
    last_run_at = serializers.SerializerMethodField(read_only=True)
    status = serializers.SerializerMethodField(read_only=True)
    latest_error = serializers.SerializerMethodField(read_only=True)
    suspended = serializers.SerializerMethodField(read_only=True)
    managed_viewset_kind = serializers.SerializerMethodField(read_only=True)
    folder_id = serializers.UUIDField(source="folder.id", read_only=True, allow_null=True)
    folder_name = serializers.CharField(source="folder.name", read_only=True, allow_null=True)
    is_incremental = serializers.SerializerMethodField(
        read_only=True,
        help_text="Whether this view is set up to update incrementally. A run can still rebuild the "
        "whole table, for example on the first run or after the query changes.",
    )
    engine = ViewEngineSerializer(read_only=True, help_text=VIEW_ENGINE_HELP_TEXT)

    class Meta:
        model = DataWarehouseSavedQuery
        fields = [
            "id",
            "deleted",
            "name",
            "created_by",
            "created_at",
            "description",
            "sync_frequency",
            "columns",
            "status",
            "last_run_at",
            "managed_viewset_kind",
            "folder_id",
            "folder_name",
            "latest_error",
            "suspended",
            "is_materialized",
            "is_incremental",
            "origin",
            "is_test",
            "expires_at",
            "user_access_level",
            "engine",
        ]
        read_only_fields = fields
