"""The saved-query viewset and the request bodies of its actions."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, cast

from django.db import transaction
from django.db.models import Expression, JSONField, Model, Value
from django.db.models.fields.json import KeyTransform

import structlog
from asgiref.sync import async_to_sync
from drf_spectacular.utils import OpenApiResponse, extend_schema
from opentelemetry import trace
from rest_framework import exceptions, filters, request, response, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from posthog.hogql.database.database import Database

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import BoundedPageNumberPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import SessionAuthentication
from posthog.event_usage import report_user_action
from posthog.exceptions import Conflict
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.models import User
from posthog.models.activity_logging.activity_log import Change, Detail, load_activity, log_activity
from posthog.models.activity_logging.activity_page import activity_page_response, parse_activity_page_params
from posthog.rate_limit import (
    MaterializationRateThrottle,
    ModelRenameBurstRateThrottle,
    ModelRenameSustainedRateThrottle,
    ResumeBurstRateThrottle,
    ResumeSchedulesBurstRateThrottle,
    ResumeSchedulesSustainedRateThrottle,
    ResumeSustainedRateThrottle,
    RunSavedQueryRateThrottle,
)
from posthog.temporal.common.client import sync_connect

from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.data_modeling.backend.facade.api import (
    MaterializationAlreadyRunningError,
    MaterializationEngine,
    MaterializationFailedError,
    MaterializationForbiddenError,
    MaterializationRanRecentlyError,
    MaterializationRefusedError,
    MaterializationRunDirection,
    ModelRenameBlockedError,
    ModelRenamePlan,
    ModelRenamePlanStaleError,
    ModelRenameRefusedError,
    SavedQueryNotFoundError,
    allowed_saved_query_ids,
    apply_model_rename,
    delete_saved_query_by_id,
    disable_saved_query_materialization,
    enable_saved_query_materialization,
    plan_model_rename,
    run_related_node_materializations,
)
from products.data_modeling.backend.facade.contracts import VIEW_ENGINE_ANNOTATIONS
from products.data_modeling.backend.facade.flags import is_managed_viewset_enabled
from products.data_modeling.backend.facade.models import (
    DataModelingJob,
    DataModelingJobEngine,
    DataWarehouseSavedQuery,
    Node,
    NodeType,
)
from products.managed_warehouse.backend.facade.sql_editor import managed_trino_query_flag_enabled
from products.warehouse_sources.backend.facade.api import team_has_had_direct_query_source
from products.warehouse_sources.backend.facade.models import sync_frequency_to_sync_frequency_interval

from . import editing, incremental_config, lifecycle, lineage, sync_cadence, view_state
from .rename_reporting import RENAME_EVENT, RenameReport, RenameStage, route_saved_query_id

logger = structlog.get_logger(__name__)


def _view_engine_annotations(*, read_query_keys: bool) -> dict[str, Expression]:
    """Annotations that let `ViewEngine.from_annotated` build the engine of a row whose `query` is deferred.

    Reading the keys still detoasts `query`. With `read_query_keys=False` every row reads as ClickHouse.
    """
    if read_query_keys:
        return {name: KeyTransform(key, "query") for key, name in VIEW_ENGINE_ANNOTATIONS.items()}
    return {name: Value(None, output_field=JSONField()) for name in VIEW_ENGINE_ANNOTATIONS.values()}


@dataclass(frozen=True, kw_only=True)
class _CancelTarget:
    workflow_id: str
    workflow_run_id: str | None


HAS_DEPENDENTS_CODE = "has_dependents"


class DependentsValidationError(serializers.ValidationError):
    """A refused delete, carrying the blocked view's node id for a link to its lineage.

    exceptions_hog renders only str, list, or {field: message} details, so the id travels on
    `extra`, which the handler attaches to the response verbatim.
    """

    def __init__(self, detail: str, node_id: str | None = None) -> None:
        super().__init__(detail, code=HAS_DEPENDENTS_CODE)
        if node_id:
            self.extra = {"node_id": node_id}


class DataWarehouseSavedQueryPagination(BoundedPageNumberPagination):
    page_size = 1000


class SavedQueryResumeRequestSerializer(serializers.Serializer):
    """Body of the `resume` action."""

    engine = serializers.ChoiceField(
        choices=MaterializationEngine.choices,
        required=False,
        help_text=(
            "Resume only this engine's materialization: 'clickhouse' or 'trino' (the managed warehouse). "
            "Omit it to resume every engine the query is suspended on."
        ),
    )


class SavedQueryResumeSerializer(serializers.Serializer):
    resumed = serializers.BooleanField(help_text="False when the query's materialization was not suspended.")


MAX_RESUME_SCHEDULES_VIEW_IDS = 20


class SavedQueryResumeSchedulesRequestSerializer(serializers.Serializer):
    """Body of the `resume_schedules` action."""

    view_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        max_length=MAX_RESUME_SCHEDULES_VIEW_IDS,
        help_text=(
            f"Ids of the saved queries to resume, at most {MAX_RESUME_SCHEDULES_VIEW_IDS}. An id is ignored when "
            "it is not in this project, has been deleted, is not suspended, or you cannot edit it. It is also "
            "ignored when its query reads a table or property you cannot read, or no longer resolves."
        ),
    )


class SavedQueryRunSerializer(serializers.Serializer):
    """Body of the `run` action."""

    full_refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Rebuild the whole table instead of updating it incrementally. Has no effect on a "
        "view that is not incremental. This is how you reprocess history after changing what the "
        "query means without changing its text, or after upstream data was corrected.",
    )
    direction = serializers.ChoiceField(
        choices=MaterializationRunDirection.choices,
        required=False,
        help_text=(
            "Run this view with all upstream dependencies or all downstream dependents. "
            "Omit this field to run only this view. You cannot use it with full_refresh."
        ),
    )
    engine = serializers.ChoiceField(
        choices=MaterializationEngine.choices,
        required=False,
        default=MaterializationEngine.CLICKHOUSE,
        help_text=(
            "Where to build the views. 'clickhouse' (the default) refreshes the tables that queries read. "
            "'trino' builds the same views on the organization's managed warehouse only, and leaves the "
            "ClickHouse tables as they are. 'trino' returns 403 when the organization has no managed "
            "warehouse, and 409 while another managed warehouse run of these views is in progress."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("direction") and attrs["full_refresh"]:
            raise serializers.ValidationError(
                {"full_refresh": "You cannot use full_refresh with an upstream or downstream run."}
            )
        return attrs


class SavedQueryRunSkippedNodeSerializer(serializers.Serializer):
    node_id = serializers.UUIDField(help_text="The data model node left out of the run.")
    name = serializers.CharField(help_text="Name of the view left out of the run.")
    reason = serializers.CharField(
        help_text="Why the view was left out: its query doesn't compile, or it depends on a view whose query doesn't compile."
    )


class SavedQueryRunResponseSerializer(serializers.Serializer):
    node_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="The data model nodes included in the run.",
    )
    skipped = SavedQueryRunSkippedNodeSerializer(
        many=True,
        help_text=(
            "Views an upstream or downstream run selected but left out, because their query doesn't compile or "
            "they depend on one that doesn't. Their sources can't be checked against your access, so they don't "
            "run. Always empty for a run of only this view."
        ),
    )


class SavedQueryMaterializeSerializer(serializers.Serializer):
    """Body of the `materialize` action: which cadence to enable materialization at."""

    sync_frequency = sync_cadence.SyncFrequencyField(
        choices=sync_cadence.MATERIALIZE_SYNC_FREQUENCY_CHOICES,
        allow_null=False,
        default=sync_cadence.DEFAULT_MATERIALIZE_SYNC_FREQUENCY,
        help_text=(
            "How often to refresh the materialized table, defaulting to daily. Rejected with a 400 when it falls "
            "outside what the query's lineage allows: no more often than its sources deliver new data, and no less "
            "often than a downstream view or endpoint needs."
        ),
    )


RENAME_NAME_HELP_TEXT = "The model's new name."
RENAME_BLOCKED_DETAIL = (
    "A view that references this one cannot be updated, so the rename was not applied. "
    "Request the rename plan to see which one."
)
RENAME_NEEDS_EDIT_ACCESS_DETAIL = "You need edit access to every model that reads this model to rename it."
RENAME_PLAN_STALE_DETAIL = (
    "The views that reference this one changed after the rename plan was made. Request the plan again."
)


class SavedQueryRenamePlanRequestSerializer(serializers.Serializer):
    """Body of the `rename_plan` action."""

    name = serializers.CharField(help_text=RENAME_NAME_HELP_TEXT)


class SavedQueryRenameRequestSerializer(serializers.Serializer):
    """Body of the `rename` action."""

    name = serializers.CharField(help_text=RENAME_NAME_HELP_TEXT)
    plan_token = serializers.CharField(
        help_text="The plan_token of the rename plan you reviewed for this name. The rename is refused "
        "with a 409 when the models that read this model changed after that plan was made."
    )


class SavedQueryRenameRewriteSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Id of the model whose query the rename updates.")
    name = serializers.CharField(help_text="Name of that model.")
    before = serializers.CharField(help_text="The model's SQL now.")
    after = serializers.CharField(help_text="The model's SQL after the rename. Only the references change.")


class SavedQueryRenameBlockedSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Id of the model whose query cannot be updated.")
    name = serializers.CharField(help_text="Name of that model.")
    reason = serializers.CharField(
        help_text="Why its query cannot be updated, as a sentence to show the user: the SQL is not valid HogQL, "
        "or the updated SQL could not be proven equivalent to the original."
    )


class SavedQueryRenameJoinSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Id of the saved join the rename updates.")
    # The metaclass moves declared fields off the class, so this does not replace `Field.field_name` at runtime.
    field_name = serializers.CharField(  # type: ignore[assignment]
        help_text="Name of the join field on the source table."
    )
    source_table_name_before = serializers.CharField(help_text="The join's source table now.")
    source_table_name_after = serializers.CharField(help_text="The join's source table after the rename.")
    joining_table_name_before = serializers.CharField(help_text="The table the join joins now.")
    joining_table_name_after = serializers.CharField(help_text="The table the join joins after the rename.")


class SavedQueryRenamePlanSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="The name the model is stored under after the rename.")
    dependents = SavedQueryRenameRewriteSerializer(
        many=True, help_text="The models that read this model, with their SQL before and after."
    )
    blocked = SavedQueryRenameBlockedSerializer(
        many=True,
        help_text="The models that read this model and whose SQL cannot be updated. "
        "The rename is refused while any model is blocked.",
    )
    joins = SavedQueryRenameJoinSerializer(
        many=True,
        help_text="The saved joins that name this model as their source or joining table. "
        "The rename changes that name to the new one.",
    )
    plan_token = serializers.CharField(help_text="Send this back to the `rename` action to apply this plan.")


class SavedQueryListQuerySerializer(serializers.Serializer):
    include_columns = serializers.BooleanField(
        default=True,
        help_text="Include column definitions. Set to false for table-only lists.",
    )


class DataWarehouseSavedQueryViewSet(TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.ModelViewSet):
    """
    Create, Read, Update and Delete Warehouse Tables.
    """

    scope_object = "warehouse_view"
    queryset = DataWarehouseSavedQuery.objects.all()
    serializer_class = editing.DataWarehouseSavedQuerySerializer
    pagination_class = DataWarehouseSavedQueryPagination
    filter_backends = [filters.SearchFilter]
    search_fields = ["name"]
    ordering = "-created_at"
    _include_columns: bool = True

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        context["include_columns"] = self._include_columns
        context["report_view_actions"] = self.action in {"create", "update", "partial_update", "rename"}
        request_data = getattr(self.request, "data", {})
        # Read actions stay out: building a database selects every view in the team, SQL body
        # included, and neither serializer reads it. Only the write paths below do, to check a
        # name collision and to resolve a query's source tables.
        should_include_database = self.action in {"create", "rename", "rename_plan"} or (
            self.action in {"update", "partial_update"} and ("name" in request_data or "query" in request_data)
        )

        if should_include_database:
            context["database"] = Database.create_for(
                team_id=self.team_id, user=cast(User, self.request.user), trigger="saved_query_save"
            )
        return context

    @validated_request(
        query_serializer=SavedQueryListQuerySerializer,
        responses={200: OpenApiResponse(response=view_state.DataWarehouseSavedQueryMinimalSerializer(many=True))},
    )
    def list(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        self._include_columns = request.validated_query_data["include_columns"]
        listed = super().list(request, *args, **kwargs)
        trace.get_current_span().set_attribute("saved_query_count", len(listed.data["results"]))
        return listed

    def get_serializer_class(self):
        if self.action == "list":
            return view_state.DataWarehouseSavedQueryMinimalSerializer
        return editing.DataWarehouseSavedQuerySerializer

    def safely_get_queryset(self, queryset):
        base_queryset = (
            queryset.prefetch_related(
                "created_by",
                "managed_viewset",
                "column_annotations",
            )
            # Both serializers read `folder.id` and `folder.name`, so without the join Django
            # fetches the folder once per foldered view.
            .select_related("folder")
            .exclude(deleted=True)
            .order_by(self.ordering)
        )

        # Hide endpoint-origin saved queries from the list view — they belong to the endpoints UI.
        # Allow retrieve so the Node detail page can fetch them by ID.
        if self.action == "list":
            # The list serializer reads none of these large JSONB columns. Left in the SELECT,
            # Postgres detoasts each one per view, and a page holds up to a thousand views.
            base_queryset = base_queryset.exclude(origin=DataWarehouseSavedQuery.Origin.ENDPOINT).defer(
                "query", "external_tables", "incremental_state"
            )
            # Reading the engine keys still detoasts `query`, so only teams that can save raw Trino views or
            # views on a direct connection pay for it. The flag check is read-only. The editor's access check
            # can promote the warehouse lifecycle, which a list must not do.
            read_query_keys = managed_trino_query_flag_enabled(
                self.team.organization_id
            ) or team_has_had_direct_query_source(self.team.pk)
            base_queryset = base_queryset.annotate(
                **_view_engine_annotations(read_query_keys=read_query_keys),
                **view_state.serving_run_annotations(),
            )

        if self.action == "list" and not self._include_columns:
            base_queryset = base_queryset.defer("columns")

        # Detect whether we should include managed views in the queryset
        if not is_managed_viewset_enabled(self.team):
            base_queryset = base_queryset.filter(managed_viewset__isnull=True)

        return base_queryset

    def create(self, request, *args, **kwargs):
        # Check for UPSERT logic
        saved_query = (
            DataWarehouseSavedQuery.objects.exclude(deleted=True)
            .filter(team_id=self.team_id, name=request.data.get("name"))
            .first()
        )
        if saved_query:
            # The UPSERT branch updates an existing row without going through get_object(),
            # so run object-level permission checks explicitly to honor per-object access controls.
            self.check_object_permissions(request, saved_query)
            serializer = self.get_serializer(saved_query, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)
            return Response(serializer.data, status=status.HTTP_200_OK)
        else:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            # Create logic
            self.perform_create(serializer)
            return Response(serializer.data, status=status.HTTP_201_CREATED)

    def destroy(self, request: request.Request, *args: Any, **kwargs: Any) -> response.Response:
        from products.data_modeling.backend.facade.api import HasDependentsError, describe_dependents

        instance: DataWarehouseSavedQuery = self.get_object()
        name = instance.name
        try:
            delete_saved_query_by_id(
                self.team_id, instance.id, user=cast(User, request.user), was_impersonated=is_impersonated(request)
            )
        except HasDependentsError as dependents_error:
            visible = lifecycle.visible_dependents(dependents_error.dependents, self.user_access_control)
            raise DependentsValidationError(
                describe_dependents(name, visible, any_hidden=len(visible) < len(dependents_error.dependents)),
                node_id=lifecycle.refusal_node_id(dependents_error, visible, self.user_access_control),
            )

        return response.Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=SavedQueryRunSerializer,
        responses={
            200: SavedQueryRunResponseSerializer,
            400: OpenApiResponse(
                description="The body is invalid, the view can't be materialized, or this view's query doesn't compile."
            ),
            403: OpenApiResponse(
                description="You can't edit every view in the run, a view in the run reads a table you don't have access to, or engine is 'trino' and the organization has no managed warehouse."
            ),
            409: OpenApiResponse(
                description="engine is 'trino' and a managed warehouse run is already in progress, or the run started from the PostHog app and a view it would build is still running."
            ),
            429: OpenApiResponse(
                description="Every view this run would build ran too recently and has not changed since. Runs with engine 'trino' and runs started from the PostHog app have no such limit; the app refuses a run only while a view is still running. The Retry-After header gives the wait in seconds."
            ),
        },
    )
    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["warehouse_view:write"],
        throttle_classes=[RunSavedQueryRateThrottle],
    )
    def run(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Run this saved query."""
        from products.data_modeling.backend.facade.api import (
            TRINO_INCREMENTAL_SCOPE,
            MaterializationRunTrigger,
            MissingDagNodeError,
            StartedNodeRun,
            assert_user_can_read_saved_query,
            clear_incremental_state,
            materialize_saved_query,
            raise_if_manual_run_is_refused,
            run_trino_node_materializations,
        )

        body = SavedQueryRunSerializer(data=request.data)
        body.is_valid(raise_exception=True)

        saved_query = self.get_object()
        materialize = saved_query.engine.can_materialize
        if not materialize.available:
            raise exceptions.ValidationError(detail=materialize.reason)
        on_trino = body.validated_data["engine"] == MaterializationEngine.TRINO
        direction = body.validated_data.get("direction")
        from_browser_session = isinstance(request.successful_authenticator, SessionAuthentication)

        try:
            if direction or on_trino:
                node = (
                    Node.objects.filter(team_id=self.team_id, saved_query_id=saved_query.id)
                    .order_by("created_at")
                    .first()
                )
                if node is None:
                    raise MissingDagNodeError
                hidden_types = (
                    frozenset()
                    if self.user_access_control.check_access_level_for_resource("data_catalog", required_level="viewer")
                    else frozenset({NodeType.METRIC})
                )
                if on_trino:
                    run = run_trino_node_materializations(
                        self.team_id,
                        node.id,
                        direction=direction,
                        user=cast(User, request.user),
                        full_refresh=body.validated_data["full_refresh"],
                        hidden_types=hidden_types,
                    )
                else:
                    run = run_related_node_materializations(
                        self.team_id,
                        node.id,
                        direction=direction,
                        user=cast(User, request.user),
                        from_browser_session=from_browser_session,
                        hidden_types=hidden_types,
                    )
            else:
                # A run publishes the view's rows, so it needs the same read access to the sources as the paths above.
                assert_user_can_read_saved_query(saved_query, cast(User, request.user))
                # Checked before the watermark is dropped below, so a refused full refresh changes nothing.
                raise_if_manual_run_is_refused(self.team_id, saved_query.id, from_browser_session=from_browser_session)
                if body.validated_data["full_refresh"]:
                    # Dropping the watermark is the whole mechanism: the next run finds no progress to
                    # build on and rebuilds. Commit it before dispatch, and outside any transaction the
                    # dispatch could roll back, or the worker reads the old watermark and runs
                    # incrementally instead.
                    clear_incremental_state(saved_query)
                    clear_incremental_state(saved_query, scope=TRINO_INCREMENTAL_SCOPE)
                node_id = materialize_saved_query(
                    saved_query, trigger=MaterializationRunTrigger.MANUAL, triggered_by_id=request.user.pk
                )
                run = StartedNodeRun(node_ids=[str(node_id)], skipped=[])
        except MissingDagNodeError:
            raise exceptions.ValidationError(
                detail="This view isn't fully set up to materialize. Save the query again, then try syncing."
            )
        except MaterializationForbiddenError as error:
            raise exceptions.PermissionDenied(str(error))
        except MaterializationAlreadyRunningError as error:
            raise Conflict(str(error))
        except MaterializationRanRecentlyError as error:
            raise exceptions.Throttled(wait=error.retry_after_seconds, detail=str(error))

        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team_id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=saved_query.id,
            scope="DataWarehouseSavedQuery",
            activity="sync_triggered",
            detail=Detail(name=saved_query.name),
        )

        return response.Response(SavedQueryRunResponseSerializer(run).data, status=status.HTTP_200_OK)

    @extend_schema(
        request=incremental_config.CheckIncrementalSerializer,
        responses={200: incremental_config.IncrementalEligibilitySerializer},
    )
    @action(
        methods=["POST"],
        detail=False,
        required_scopes=["warehouse_view:read"],
        throttle_classes=[incremental_config.CheckIncrementalThrottle],
    )
    def check_incremental(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Report whether a query can be materialized incrementally, without running it.

        Parses the SQL only, so it is cheap enough to call from the editor as the user types. Lets
        the editor explain why the incremental option is unavailable before anything is saved.
        """
        from products.data_modeling.backend.facade.api import (
            IncrementalConfig,
            check_incremental_eligibility,
            definition_database,
        )

        body = incremental_config.CheckIncrementalSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data

        config = None
        if data.get("incremental_key") and data.get("unique_key"):
            config = IncrementalConfig(
                incremental_key=data["incremental_key"],
                unique_key=tuple(data["unique_key"]),
                lookback_seconds=data.get("lookback_seconds", 0),
            )

        result = check_incremental_eligibility(
            data["query"],
            config,
            database=definition_database(self.team_id, user=cast(User, request.user)),
        )
        return response.Response(
            incremental_config.IncrementalEligibilitySerializer(
                {
                    "eligible": result.eligible,
                    "key_candidates": result.key_candidates,
                    "unique_key_candidates": result.unique_key_candidates,
                    "key_candidate_types": result.key_candidate_types,
                    "blockers": result.blockers,
                    "warnings": result.warnings,
                }
            ).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=SavedQueryResumeRequestSerializer, responses={200: SavedQueryResumeSerializer})
    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["warehouse_view:write"],
        throttle_classes=[ResumeBurstRateThrottle, ResumeSustainedRateThrottle],
    )
    def resume(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Resume materialization suspended after repeated failures.

        Scheduled runs skip a suspended model and everything downstream of it, so it cannot succeed
        its way back on its own.
        """
        from products.data_modeling.backend.facade.api import (
            assert_user_can_read_saved_query,
            is_saved_query_suspended,
            unsuspend_saved_query,
        )

        body = SavedQueryResumeRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        engine = body.validated_data.get("engine")
        saved_query = self.get_object()
        if not is_saved_query_suspended(saved_query.team_id, saved_query.id, engine=engine):
            return response.Response({"resumed": False}, status=status.HTTP_200_OK)
        assert_user_can_read_saved_query(saved_query, cast(User, request.user))
        resumed = unsuspend_saved_query(saved_query, engine=engine)

        return response.Response({"resumed": bool(resumed)}, status=status.HTTP_200_OK)

    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["warehouse_view:write"],
        throttle_classes=[MaterializationRateThrottle],
    )
    def revert_materialization(self, request: request.Request, *args, **kwargs) -> response.Response:
        """
        Undo materialization, revert back to the original view.
        (i.e. delete the materialized table and the schedule)
        """
        saved_query: DataWarehouseSavedQuery = self.get_object()

        try:
            disable_saved_query_materialization(
                self.team_id,
                saved_query.id,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
            )
        except SavedQueryNotFoundError:
            raise exceptions.NotFound()
        except MaterializationForbiddenError as e:
            raise exceptions.PermissionDenied(str(e))
        except (MaterializationRefusedError, MaterializationFailedError) as e:
            raise serializers.ValidationError(str(e))

        return response.Response(status=status.HTTP_200_OK)

    @extend_schema(request=SavedQueryMaterializeSerializer, responses={200: None})
    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["warehouse_view:write"],
        throttle_classes=[MaterializationRateThrottle],
    )
    def materialize(self, request: request.Request, *args, **kwargs) -> response.Response:
        """
        Enable materialization for this saved query, at the requested sync frequency or daily.
        """
        saved_query: DataWarehouseSavedQuery = self.get_object()
        materialize = saved_query.engine.can_materialize
        if not materialize.available:
            raise serializers.ValidationError(materialize.reason)

        params = SavedQueryMaterializeSerializer(data=request.data)
        params.is_valid(raise_exception=True)

        try:
            enable_saved_query_materialization(
                self.team_id,
                saved_query.id,
                user=cast(User, request.user),
                frequency_target=sync_frequency_to_sync_frequency_interval(params.validated_data["sync_frequency"]),
                visible_blocker_names=lambda bounds: sync_cadence.visible_blocker_names(
                    bounds, self.user_access_control, team_id=self.team_id
                ),
                was_impersonated=is_impersonated(request),
            )
        except SavedQueryNotFoundError:
            raise exceptions.NotFound()
        except MaterializationForbiddenError as e:
            raise exceptions.PermissionDenied(str(e))
        except MaterializationRefusedError as e:
            raise serializers.ValidationError(str(e))
        except MaterializationFailedError as e:
            return response.Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return response.Response(status=status.HTTP_200_OK)

    @extend_schema(request=SavedQueryResumeSchedulesRequestSerializer, responses={202: None})
    @action(
        methods=["POST"],
        detail=False,
        required_scopes=["warehouse_view:write"],
        throttle_classes=[ResumeSchedulesBurstRateThrottle, ResumeSchedulesSustainedRateThrottle],
    )
    def resume_schedules(self, request: request.Request, *args, **kwargs) -> response.Response:
        """
        Resume materialization for several models that were suspended after repeated failures.

        Accepts a list of view IDs in the request body: {"view_ids": ["id1", "id2", ...]}
        This endpoint is idempotent - calling it on models that are already running is safe.
        """
        from products.data_modeling.backend.facade.api import (
            assert_user_can_read_saved_query,
            is_saved_query_suspended,
            unsuspend_saved_query,
        )

        serializer = SavedQueryResumeSchedulesRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Skip rather than refuse, so one id the caller cannot edit does not cost them the rest of
        # the batch. Every skipped id looks the same from outside, whether it is absent, in another
        # project, deleted, or denied - the response would otherwise confirm that a model exists.
        candidates = list(
            DataWarehouseSavedQuery.objects.filter(
                id__in=serializer.validated_data["view_ids"], team_id=self.team_id
            ).exclude(deleted=True)
        )
        self.user_access_control.preload_object_access_controls(cast(list[Model], candidates))
        editable = []
        for saved_query in candidates:
            if self.user_access_control.check_access_level_for_object(saved_query, "editor"):
                editable.append(saved_query)
        for saved_query in editable:
            if not is_saved_query_suspended(saved_query.team_id, saved_query.id):
                continue
            try:
                assert_user_can_read_saved_query(saved_query, cast(User, request.user))
            except (exceptions.PermissionDenied, exceptions.ValidationError):
                continue
            unsuspend_saved_query(saved_query)
        return response.Response(status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        request=lineage.SavedQueryLineageRequestSerializer, responses={200: lineage.SavedQueryAncestorsSerializer}
    )
    @action(methods=["POST"], detail=True)
    def ancestors(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Return the ancestors of this saved query.

        By default, we return every ancestor. The `level` parameter bounds how many hops back
        to walk, so 1 gives the immediate parents.
        """
        saved_query = self.get_object()
        ancestors = lineage._related_saved_queries(
            saved_query,
            self.user_access_control,
            upstream=True,
            max_depth=lineage._parse_level(request),
        )
        return response.Response({"ancestors": ancestors})

    @extend_schema(
        request=lineage.SavedQueryLineageRequestSerializer, responses={200: lineage.SavedQueryDescendantsSerializer}
    )
    @action(methods=["POST"], detail=True)
    def descendants(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Return the descendants of this saved query.

        By default, we return every descendant. The `level` parameter bounds how many hops
        forward to walk, so 1 gives the immediate children.
        """
        saved_query = self.get_object()
        descendants = lineage._related_saved_queries(
            saved_query,
            self.user_access_control,
            upstream=False,
            max_depth=lineage._parse_level(request),
        )
        return response.Response({"descendants": descendants})

    @action(methods=["GET"], detail=True, required_scopes=["activity_log:read"])
    def activity(self, request: request.Request, **kwargs):
        page_params = parse_activity_page_params(request)

        item_id = kwargs["pk"]
        if not DataWarehouseSavedQuery.objects.filter(id=item_id, team_id=self.team_id).exists():
            return Response(status=status.HTTP_404_NOT_FOUND)

        activity_page = load_activity(
            scope="DataWarehouseSavedQuery",
            team_id=self.team_id,
            item_ids=[str(item_id)],
            limit=page_params.limit,
            page=page_params.page,
        )
        return activity_page_response(activity_page, page_params.limit, page_params.page, request)

    @action(methods=["POST"], detail=True)
    def cancel(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Cancel a running saved query workflow."""
        saved_query = self.get_object()

        targets = {
            _CancelTarget(workflow_id=job.workflow_id, workflow_run_id=job.workflow_run_id)
            for job in DataModelingJob.objects.filter(
                team_id=self.team_id,
                saved_query=saved_query,
                status=DataModelingJob.Status.RUNNING,
            )
            if job.workflow_id
        }

        if not targets:
            return response.Response(
                {"error": "Cannot cancel a query that is not running"}, status=status.HTTP_400_BAD_REQUEST
            )

        temporal = sync_connect()
        failed = False

        for target in sorted(targets, key=lambda target: target.workflow_id):
            try:
                workflow_handle = temporal.get_workflow_handle(target.workflow_id, run_id=target.workflow_run_id)
                async_to_sync(workflow_handle.cancel)()
            except Exception as e:
                failed = True
                logger.exception(
                    "Failed to cancel workflow",
                    saved_query_id=str(saved_query.id),
                    workflow_id=target.workflow_id,
                    error=str(e),
                )

        if failed:
            return response.Response(
                {"error": "Failed to cancel workflow"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        saved_query.status = DataWarehouseSavedQuery.Status.CANCELLED
        saved_query.save()

        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team_id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=saved_query.id,
            scope="DataWarehouseSavedQuery",
            activity="sync_cancelled",
            detail=Detail(name=saved_query.name),
        )

        return response.Response(status=status.HTTP_200_OK)

    def _validated_new_name(self, saved_query: DataWarehouseSavedQuery, name: str) -> tuple[str, dict[str, Any]]:
        """The validated name, and the serializer context it was checked with, which carries a built database."""
        serializer = self.get_serializer(saved_query, data={"name": name}, partial=True)
        serializer.is_valid(raise_exception=True)
        new_name = serializer.validated_data["name"]
        if new_name == saved_query.name:
            raise serializers.ValidationError({"name": "The model already has this name."})
        return new_name, serializer.context

    def _require_edit_access(self, plan: ModelRenamePlan) -> None:
        # A rename writes the SQL of every model it lists, so it needs the same access as editing each one.
        ids = [item.saved_query_id for item in (*plan.rewrites, *plan.blocked)]
        if ids and not set(ids) <= allowed_saved_query_ids(
            self.team_id, self.user_access_control, required_level="editor", ids=ids
        ):
            raise exceptions.PermissionDenied(RENAME_NEEDS_EDIT_ACCESS_DETAIL)

    def _send_rename_report(self, report: RenameReport, error: Exception | None) -> None:
        properties = report.properties(error)
        if properties is None:
            return
        try:
            report_user_action(self.request.user, RENAME_EVENT, properties, team=self.team, request=self.request)
            return
        except Exception:
            # A malformed optional header, such as a Referer that does not parse, makes the properties taken from
            # the request raise. A caller controls that header, so this failure is logged but not sent to error
            # tracking. The retry below sends the event without those properties.
            logger.warning(
                "Failed to report rename with request properties", analytics_event=RENAME_EVENT, exc_info=True
            )
        try:
            report_user_action(self.request.user, RENAME_EVENT, properties, team=self.team)
        except Exception as reporting_error:
            capture_exception(reporting_error)
            logger.exception("Failed to report rename", analytics_event=RENAME_EVENT)

    @contextmanager
    def _reporting_rename(self, stage: RenameStage) -> Iterator[RenameReport]:
        """Report one event for the request, whatever way it ends, and let the error go on unchanged."""
        report = RenameReport(stage=stage, saved_query_id=route_saved_query_id(self.kwargs.get("pk")))
        try:
            yield report
        except Exception as error:
            self._send_rename_report(report, error)
            raise
        self._send_rename_report(report, None)

    @extend_schema(
        request=SavedQueryRenamePlanRequestSerializer,
        responses={
            200: SavedQueryRenamePlanSerializer,
            403: OpenApiResponse(description=RENAME_NEEDS_EDIT_ACCESS_DETAIL),
        },
    )
    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["warehouse_view:write"],
        throttle_classes=[ModelRenameBurstRateThrottle, ModelRenameSustainedRateThrottle],
    )
    def rename_plan(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Show what renaming this model changes in the models that read it and the joins that name it.

        Changes nothing.
        """
        with self._reporting_rename("plan") as report:
            saved_query: DataWarehouseSavedQuery = self.get_object()
            body = SavedQueryRenamePlanRequestSerializer(data=request.data)
            body.is_valid(raise_exception=True)
            new_name, _ = self._validated_new_name(saved_query, body.validated_data["name"])

            started = time.monotonic()
            try:
                plan = plan_model_rename(self.team, saved_query.id, new_name)
            except ModelRenameRefusedError as error:
                raise serializers.ValidationError(str(error))
            finally:
                report.duration_ms = round((time.monotonic() - started) * 1000)
            report.plan = plan
            self._require_edit_access(plan)
        payload = {
            "name": new_name,
            "dependents": [
                {"id": item.saved_query_id, "name": item.name, "before": item.before, "after": item.after}
                for item in plan.rewrites
            ],
            "blocked": [{"id": item.saved_query_id, "name": item.name, "reason": item.reason} for item in plan.blocked],
            "joins": [
                {
                    "id": item.join_id,
                    "field_name": item.field_name,
                    "source_table_name_before": item.source_table_name_before,
                    "source_table_name_after": item.source_table_name_after,
                    "joining_table_name_before": item.joining_table_name_before,
                    "joining_table_name_after": item.joining_table_name_after,
                }
                for item in plan.joins
            ],
            "plan_token": plan.token,
        }
        return response.Response(SavedQueryRenamePlanSerializer(payload).data)

    @extend_schema(
        request=SavedQueryRenameRequestSerializer,
        responses={
            200: editing.DataWarehouseSavedQuerySerializer,
            403: OpenApiResponse(description=RENAME_NEEDS_EDIT_ACCESS_DETAIL),
            409: OpenApiResponse(description=RENAME_PLAN_STALE_DETAIL),
        },
    )
    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["warehouse_view:write"],
        throttle_classes=[ModelRenameBurstRateThrottle, ModelRenameSustainedRateThrottle],
    )
    def rename(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Rename this model and update the models that read it and the joins that name it, in one change.

        Every reference to the old name becomes the new name, and keeps its `models.` prefix if it had one.
        The update does not change what those models compute, so none of them is rebuilt. Nothing is renamed
        when any of them is blocked.
        """
        from products.data_modeling.backend.facade.api import assert_user_can_read_saved_query

        with self._reporting_rename("apply") as report:
            saved_query: DataWarehouseSavedQuery = self.get_object()
            body = SavedQueryRenameRequestSerializer(data=request.data)
            body.is_valid(raise_exception=True)
            old_name = saved_query.name
            new_name, context = self._validated_new_name(saved_query, body.validated_data["name"])
            if saved_query.engine.can_materialize.available:
                assert_user_can_read_saved_query(
                    saved_query, cast(User, request.user), database=context.get("database")
                )

            def authorize(plan: ModelRenamePlan) -> None:
                report.plan = plan
                self._require_edit_access(plan)

            with transaction.atomic():
                user = cast(User, request.user)
                was_impersonated = is_impersonated(request)
                started = time.monotonic()
                try:
                    report.plan = apply_model_rename(
                        self.team,
                        saved_query.id,
                        new_name,
                        body.validated_data["plan_token"],
                        authorize=authorize,
                        user=user,
                        was_impersonated=was_impersonated,
                    )
                except ModelRenamePlanStaleError:
                    raise Conflict(RENAME_PLAN_STALE_DETAIL)
                except ModelRenameBlockedError:
                    raise serializers.ValidationError(RENAME_BLOCKED_DETAIL)
                except ModelRenameRefusedError as error:
                    raise serializers.ValidationError(str(error))
                except DataWarehouseSavedQuery.DoesNotExist:
                    raise exceptions.NotFound()
                finally:
                    report.duration_ms = round((time.monotonic() - started) * 1000)
                log_activity(
                    organization_id=self.team.organization_id,
                    team_id=self.team_id,
                    user=user,
                    was_impersonated=was_impersonated,
                    item_id=saved_query.id,
                    scope="DataWarehouseSavedQuery",
                    activity="updated",
                    detail=Detail(
                        name=new_name,
                        changes=[
                            Change(
                                type="DataWarehouseSavedQuery",
                                action="changed",
                                field="name",
                                before=old_name,
                                after=new_name,
                            )
                        ],
                    ),
                )
        saved_query.refresh_from_db()
        # The context the name was validated with: a fresh one would build the team's database a third time.
        serializer = self.get_serializer_class()(saved_query, context=context)
        # Reported after the commit, with the same properties a rename through PATCH reports.
        serializer._report_view_action(
            "view updated",
            saved_query,
            {
                "query_changed": False,
                "name_changed": True,
                "description_changed": False,
                "sync_frequency": None,
                "soft_update": False,
                "breaking_column_change_acknowledged": False,
                "removed_column_count": 0,
                "affected_downstream_view_count": 0,
            },
            self.team,
        )
        return response.Response(serializer.data)

    @extend_schema(request=None, responses={200: lineage.SavedQueryDependenciesSerializer})
    @action(methods=["GET"], detail=True)
    def dependencies(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Return the count of immediate upstream and downstream dependencies for this saved query."""
        saved_query = self.get_object()
        return response.Response(
            {
                "upstream_count": len(
                    lineage._related_saved_queries(saved_query, self.user_access_control, upstream=True, max_depth=1)
                ),
                "downstream_count": len(
                    lineage._related_saved_queries(saved_query, self.user_access_control, upstream=False, max_depth=1)
                ),
            }
        )

    @action(methods=["GET"], detail=True, required_scopes=["warehouse_view:read"])
    def run_history(self, request: request.Request, *args, **kwargs) -> response.Response:
        """Return the recent run history (up to 5 most recent) for this materialized view."""
        saved_query = self.get_object()

        # Get the 5 most recent runs
        jobs = (
            DataModelingJob.objects.filter(
                saved_query=saved_query,
                engine=DataModelingJobEngine.CLICKHOUSE,
            )
            .order_by("-last_run_at")[:5]
            .values("status", "last_run_at")
        )

        run_history = [{"status": job["status"], "timestamp": job["last_run_at"]} for job in jobs]

        return response.Response({"run_history": run_history})
