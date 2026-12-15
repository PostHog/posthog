from __future__ import annotations

import re
import json
import uuid
import builtins
import contextvars
from collections.abc import AsyncGenerator, Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Any, Optional, cast

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError, router, transaction
from django.db.models import (
    CharField,
    Count,
    DateTimeField,
    Exists,
    F,
    FilteredRelation,
    Model,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    UUIDField,
    Value,
)
from django.db.models.functions import Cast, Coalesce
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404
from django.utils.functional import SimpleLazyObject
from django.utils.timezone import now

import structlog
import posthoganalytics
from drf_spectacular.extensions import OpenApiSerializerExtension
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field, extend_schema_view
from opentelemetry import trace
from pydantic import JsonValue
from rest_framework import exceptions, serializers, status, viewsets
from rest_framework.fields import empty
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer
from rest_framework.utils import html
from rest_framework.utils.serializer_helpers import ReturnDict

from posthog.schema import InsightVizNode

from posthog.hogql.multi_query import is_query_sharing_enabled

from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.monitoring import Feature, monitor
from posthog.api.openapi_parameters import make_filters_override_param, make_variables_override_param
from posthog.api.property_filter_access_gate import table_blocking_property_filters
from posthog.api.query_access_check import dashboard_tile_queries
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.services.query import PlannedQuery
from posthog.api.shared import SearchMatchTypeSerializerMixin, UserBasicSerializer
from posthog.api.sharing_publish_gate import (
    check_can_add_insight_to_dashboard,
    dashboard_filter_leaves,
    dashboard_shared_or_subscribed,
    denied_query_resources_where_run,
    denied_resources_in_dashboard,
    is_publicly_shared,
)
from posthog.api.streaming import sse_streaming_response
from posthog.api.tagged_item import TaggedItemSerializerMixin, TaggedItemViewSetMixin
from posthog.api.utils import action
from posthog.caching.insight_result import InsightResult
from posthog.clickhouse.client.async_task_chain import task_chain_context
from posthog.constants import GENERATED_DASHBOARD_PREFIX, AvailableFeature
from posthog.dataclasses import frozen
from posthog.event_usage import EventSource, get_event_source, report_user_action
from posthog.exceptions import InsufficientScope
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.helpers.trigram_search import (
    DESCRIPTION_FIELD,
    MAX_SEARCH_LENGTH,
    NAME_FIELD,
    apply_trigram_search,
    drop_similar_when_exact_exists,
)
from posthog.hogql_queries.apply_dashboard_filters import normalize_dashboard_filters_properties
from posthog.hogql_queries.query_runner import team_configs_for_cache_key
from posthog.hogql_queries.refresh_policy import ComputeSurface, refresh_param_present
from posthog.models.activity_logging.activity_log import ActivityLog, Change
from posthog.models.file_system.constants import DEFAULT_SURFACE, surface_q
from posthog.models.file_system.file_system import FileSystem, create_or_update_file, delete_file, join_path, split_path
from posthog.models.file_system.file_system_view_log import FileSystemViewLog
from posthog.models.group_type_mapping import (
    clear_dashboard_from_group_type_mapping,
    get_group_type_mapping_dashboard_ids,
)
from posthog.models.quick_filter import QuickFilter
from posthog.models.tag import tagify_filter
from posthog.models.tagged_item import TaggedItem
from posthog.models.user import User
from posthog.permissions import dashboard_v2_enabled, scopes_caller_lacks
from posthog.renderers import SafeJSONRenderer, ServerSentEventRenderer
from posthog.resource_limits import LimitKey, check_count_limit
from posthog.sync import database_sync_to_async
from posthog.user_permissions import UserPermissionsSerializerMixin
from posthog.utils import (
    filters_override_requested_by_client,
    safe_cache_add,
    safe_cache_delete,
    str_to_bool,
    variables_override_requested_by_client,
)

from products.access_control.backend.facade.user_access_control import (
    AccessControlLevel,
    UserAccessControl,
    access_level_satisfied_for_resource,
)
from products.access_control.backend.presentation.access_control import (
    AccessControlViewSetMixin,
    UserAccessControlSerializerMixin,
)
from products.ai_observability.backend.facade import api as ai_observability_api
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.dashboards.backend.facade.access import (
    dashboard_access_method,
    record_dashboard_access,
    record_dashboard_view,
)
from products.dashboards.backend.facade.api import (
    CannotAddToDashboard,
    add_insight_to_dashboard,
    apply_dashboard_template,
    apply_dashboard_template_json,
    board_stream_cached_event,
    create_unlisted_dashboard,
    create_widget_tiles,
    locked_insight_query,
    read_cached_tiles,
    shared_tile_work,
    tile_ids_prefetch,
    update_widget,
    validate_new_widget,
    widget_product_access_error,
)
from products.dashboards.backend.facade.contracts import (
    CachedTileResult,
    DashboardCustomizationRejected,
    DashboardQuerySharingCachedEvent,
    DashboardQuerySharingTileEvent,
    NewWidgetTile,
    WidgetPatch,
    WidgetRun,
    WidgetRunRefusal,
    WidgetRunResult,
)
from products.dashboards.backend.facade.customization import (
    clear_home_tab_dashboard,
    normalize_dashboard_customization,
    normalized_group_key,
    stored_customization,
    stored_groups,
    validate_template_groups,
    validated_group_key,
    validated_group_keys,
    without_default_settings,
)
from products.dashboards.backend.facade.enums import (
    DASHBOARD_GRID_COLUMN_COUNT,
    DASHBOARD_GRID_COMPACTION_MODES,
    DASHBOARD_GRID_SPACING_GAPS,
    DASHBOARD_TILE_GROUP_DEFAULTS,
    DASHBOARD_TILE_GROUP_DISPLAY_MODES,
    MAX_GROUP_KEY_LENGTH,
    MAX_GROUP_TITLE_LENGTH,
    MAX_GROUPS,
    MAX_TEXT_TILE_AGENT_CONTEXT_LENGTH,
    MAX_WIDGETS_BATCH_SIZE,
    CachedTileStatus,
    DashboardAccessMethod,
    DashboardTileBadge,
    ResultFormat,
)
from products.dashboards.backend.facade.query_sharing import MAX_CACHED_TILES_BATCH_SIZE, query_results_stream
from products.dashboards.backend.facade.widgets import (
    EXPECTED_WIDGET_TYPES,
    plan_widget_runs,
    public_widget_config,
    run_widget,
    widget_catalog,
    widget_feature_enabled,
)
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import ButtonTile, DashboardTile, Text
from products.dashboards.backend.models.dashboard_widget import DashboardWidget
from products.dashboards.backend.presentation.dashboard_template_json_schema_parser import (
    DashboardTemplateCreationJSONSchemaParser,
)
from products.dashboards.backend.presentation.frames import (
    FrameSerializer,
    FramesRenderer,
    cached_tile_format,
    requires_parsed_result,
)
from products.dashboards.backend.presentation.query_sharing import (
    DashboardQuerySharingParamsSerializer,
    DashboardSharingDebugSerializer,
    DashboardSharingRefreshType,
)
from products.dashboards.backend.presentation.run_insights_output import (
    RUN_INSIGHTS_DEFAULT_MAX_RESULT_CHARS,
    RUN_INSIGHTS_MAX_TOTAL_CHARS,
    RUN_INSIGHTS_MIN_TILE_CHARS,
    bound_formatted_result,
    parse_max_result_chars,
    parse_tile_ids,
    render_unsupported_result,
    tile_budget,
    tile_fits_response_budget,
    unrun_tile_results,
)
from products.dashboards.backend.presentation.serializers import DashboardTileBasicSerializer
from products.dashboards.backend.presentation.widget_openapi_serializers import (
    GROUP_TITLES_HELP_TEXT,
    GROUPS_HELP_TEXT,
    WIDGET_BATCH_ADD_OPENAPI_HELP,
    AddDashboardWidgetRequestOpenApi,
    BreakdownColorConfigSerializer,
    DashboardTileGroupSerializer,
    DashboardWidgetConfigField,
    PatchedDashboardOpenApiSerializer,
    UpdateDashboardWidgetRequestOpenApi,
    WidgetCatalogResponseSerializer,
)
from products.dashboards.backend.presentation.widget_query_throttle import get_dashboard_widget_query_throttle_error
from products.dashboards.backend.presentation.widget_rate_limits import get_widget_rate_limit_error
from products.dashboards.backend.presentation.widgets import get_widget_api_scope_error, parse_widget_type_filter
from products.mcp_analytics.backend.facade import api as mcp_analytics_api
from products.notifications.backend.facade.api import (
    NotificationData,
    NotificationType,
    Priority,
    TargetType,
    create_notification,
    has_been_dispatched,
)
from products.product_analytics.backend.facade.api import (
    insight_serializer_alerts_prefetch,
    insight_variables_for_team,
    lock_insight_for_evaluation,
)
from products.product_analytics.backend.facade.models import Insight
from products.product_analytics.backend.presentation.insight import (
    INCLUDE_DASHBOARDS_PARAMETER,
    InsightBasicSerializer,
    InsightSerializer,
    InsightViewSet,
    get_insight_type,
    log_and_report_insight_activity,
    memoize_last_call,
    viewable_insight_or_404,
)
from products.subscriptions.backend.facade.api import dashboard_ids_with_subscriptions

from ee.hogai.utils.aio import async_to_sync

if TYPE_CHECKING:
    from drf_spectacular.openapi import AutoSchema
    from drf_spectacular.utils import Direction

AGENT_CONTEXT_HELP_TEXT = (
    "Optional context that helps AI agents make consistent dashboard updates, such as Data Catalog metric names, "
    "data sources, tile-specific query assumptions, caveats, or editing guidance. PostHog's Data Catalog is the "
    "semantic layer. Store canonical metric definitions there, not in this field. "
    "An empty string or null means there is no agent context. Shared and exported dashboards, and organizations "
    "without AI data processing approval, omit this field. Max 10000 characters."
)


@contextmanager
def _customization_rejected_as_400() -> Iterator[None]:
    """Answer a rejected group key or group setting with a 400, on the rejection's field when it names one."""
    try:
        yield
    except DashboardCustomizationRejected as rejected:
        detail = rejected.message if rejected.field is None else {rejected.field: rejected.message}
        raise serializers.ValidationError(detail) from rejected


def _with_groups(customization: dict[str, Any], groups: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    customization = {key: value for key, value in customization.items() if key not in ("groups", "group_titles")}
    if groups:
        customization["groups"] = groups
    return customization


def _with_group_titles(customization: dict[str, Any], titles: dict[str, str] | None) -> dict[str, Any]:
    groups = {
        key: {field: value for field, value in group.items() if field != "title"}
        for key, group in stored_groups(customization).items()
    }
    for key, title in (titles or {}).items():
        groups.setdefault(key, {})["title"] = title
    groups = {key: group for key, group in groups.items() if group}
    if len(groups) > MAX_GROUPS:
        raise serializers.ValidationError({"group_titles": f"A dashboard can have at most {MAX_GROUPS} groups."})
    return _with_groups(customization, groups)


class _GroupDictField(serializers.DictField):
    # DRF reads a dict field that form data omits as an empty dict, and an empty dict clears the stored groups.
    def get_value(self, dictionary: Any) -> Any:
        value = super().get_value(dictionary)
        return empty if html.is_html_input(dictionary) and not value else value


def _effective_layout_compaction(customization: Any) -> str:
    layout_compaction = normalize_dashboard_customization(customization).get("layout_compaction")
    if isinstance(layout_compaction, str) and layout_compaction in DASHBOARD_GRID_COMPACTION_MODES:
        return layout_compaction
    return "vertical"


logger = structlog.get_logger(__name__)

DASHBOARD_TILE_ERROR_TYPE = "DashboardTileError"
DASHBOARD_TILE_ERROR_MESSAGE = "There is a problem loading this dashboard tile."
DASHBOARD_STREAM_ERROR_MESSAGE = "Dashboard tiles couldn't be loaded. Refresh the dashboard to try again."


def dashboard_file_system_entries(team_id: Any, ref: Any) -> QuerySet[FileSystem]:
    """
    The project-tree entries a dashboard is filed under, oldest first. Taking `OuterRef`s as well as concrete
    values lets the list annotation and the direct read share one definition, which they have to: a dashboard
    can hold several non-shortcut entries, and if the two picked different ones a move would target one and
    report the other. The arguments are `Any` because Django's lookup stubs do not admit an `OuterRef`.
    """
    return (
        FileSystem.objects.filter(surface_q(DEFAULT_SURFACE), team_id=team_id, type="dashboard", ref=ref)
        .exclude(shortcut=True)
        .order_by("id")
    )


@frozen
class FiledEntry:
    id: str
    path: str


def filed_entry(dashboard: Dashboard) -> FiledEntry | None:
    """
    Where a dashboard sits in the project tree, or None when it was never filed. Prefers the annotation
    `dangerously_get_queryset` adds, and queries only for a dashboard that never went through it, which the
    endpoints serializing an instance directly (`create_from_template_json`, `create_unlisted_dashboard`, the
    tile move and copy responses) all hand over. Those return a single dashboard, so the query cannot fan out
    over a list.
    """
    if hasattr(dashboard, "_folder_path"):
        path = dashboard._folder_path
        entry_id = dashboard._folder_id  # type: ignore[attr-defined]
        return FiledEntry(id=str(entry_id), path=path) if path and entry_id else None
    row = dashboard_file_system_entries(dashboard.team_id, str(dashboard.id)).values("id", "path").first()
    return FiledEntry(id=str(row["id"]), path=row["path"]) if row else None


DASHBOARD_SHARED_FIELDS = [
    "id",
    "name",
    "description",
    "pinned",
    "created_at",
    "created_by",
    "last_accessed_at",
    "last_viewed_at",
    "folder",
    "file_system_id",
    "file_system_path",
    "is_shared",
    "deleted",
    "creation_mode",
    "filters",
    "variables",
    "breakdown_colors",
    "data_color_theme_id",
    "tags",
    "user_access_level",
    "last_refresh",
    "persisted_filters",
    "persisted_variables",
    "team_id",
    "quick_filter_ids",
    "customization",
    "grid_spacing",
    "layout_compaction",
    "group_display",
    "groups",
    "group_titles",
]


VARIABLES_OVERRIDE_PARAM = make_variables_override_param(subject_label="dashboard", tool_name="dashboard-get")
FILTERS_OVERRIDE_PARAM = make_filters_override_param(subject_label="dashboard")
OMIT_TILE_RESULTS_PARAM = OpenApiParameter(
    "omit_tile_results",
    OpenApiTypes.BOOL,
    description=(
        "When true, return the layout and tile metadata without each insight tile's result, "
        "to be read separately through stream_query_results with cached_first. Only honored where dashboard-v2 "
        "is on. Elsewhere, and by default, tiles carry their cached results."
    ),
)


tracer = trace.get_tracer(__name__)

RUN_WIDGETS_QUERY_CONCURRENCY = 4

# One subscribe-nudge notification per (user, dashboard) within this window.
SUBSCRIBE_NUDGE_DEDUPE_TTL_SECONDS = 30 * 24 * 60 * 60

WIDGET_TYPE_API_HELP = (
    "Widget type identifier. Supported values: "
    + ", ".join(sorted(EXPECTED_WIDGET_TYPES))
    + ". Use dashboard-widget-catalog-list for per-type config_schema documentation."
)


def _run_in_context(context: contextvars.Context, work: Callable[[], WidgetRunResult]) -> WidgetRunResult:
    return context.run(work)


def _widget_run_error(tile_id: int, widget_type: str | None, error: str) -> dict[str, Any]:
    return {"tile_id": tile_id, "widget_type": widget_type, "result": None, "error": error}


def _tile_rects_overlap(rect_a: dict[str, int], rect_b: dict[str, int]) -> bool:
    return not (
        rect_a["x"] + rect_a["w"] <= rect_b["x"]
        or rect_b["x"] + rect_b["w"] <= rect_a["x"]
        or rect_a["y"] + rect_a["h"] <= rect_b["y"]
        or rect_b["y"] + rect_b["h"] <= rect_a["y"]
    )


def _compact_tile_layouts(tiles: list[DashboardTile]) -> set[int]:
    """Vertically compact tile layouts in place, mirroring the dashboard grid's default
    react-grid-layout vertical compaction (gravity up). Each breakpoint is compacted
    independently: tiles keep their x/w/h and are pulled up to the lowest free row.
    Returns the ids of tiles whose layouts changed.
    """
    for tile in tiles:
        if isinstance(tile.layouts, str):
            tile.layouts = json.loads(tile.layouts)

    changed: set[int] = set()
    breakpoints: set[str] = set()
    for tile in tiles:
        if isinstance(tile.layouts, dict):
            breakpoints.update(tile.layouts.keys())

    for breakpoint in breakpoints:
        entries = [
            tile for tile in tiles if isinstance(tile.layouts, dict) and isinstance(tile.layouts.get(breakpoint), dict)
        ]
        placed: list[dict[str, int]] = []
        for tile in DashboardTile.sort_tiles_by_layout(entries, breakpoint):
            layout = tile.layouts[breakpoint]
            rect = {"x": layout.get("x", 0), "y": layout.get("y", 0), "w": layout.get("w", 1), "h": layout.get("h", 1)}
            # Drop the tile to the lowest free row. Jump past colliding tiles rather than
            # scanning row-by-row, so an editor-supplied giant height can't blow up the loop.
            new_y = 0
            while True:
                collisions = [pr for pr in placed if _tile_rects_overlap({**rect, "y": new_y}, pr)]
                if not collisions:
                    break
                new_y = max(pr["y"] + pr["h"] for pr in collisions)
            placed.append({**rect, "y": new_y})
            if new_y != layout.get("y", 0):
                layout["y"] = new_y
                changed.add(tile.id)

    return changed


def _hogql_of(query: Any) -> str | None:
    """The HogQL a tile runs, when its insight is a SQL insight."""
    if not isinstance(query, dict):
        return None
    if query.get("kind") == "DataVisualizationNode":
        query = query.get("source")
        if not isinstance(query, dict):
            return None
    if query.get("kind") != "HogQLQuery":
        return None
    sql = query.get("query")
    return sql if isinstance(sql, str) else None


def tile_insight_prefetches() -> list[Prefetch]:
    """Prefetches every tile-serializing path needs on its tiles queryset. InsightSerializer reads
    `prefetched_tags` and `_prefetched_alerts` off each insight — a path that skips the alerts
    prefetch silently serializes `alerts: []` for every tile, hiding alert threshold lines on
    dashboards."""
    return [
        # InsightSerializer builds `dashboard_tiles` and `dashboards` from each insight's tiles. Without
        # this, every tile on the dashboard costs a query for each field that reads them.
        tile_ids_prefetch("insight__dashboard_tiles"),
        Prefetch(
            "insight__tagged_items",
            queryset=TaggedItem.objects.select_related("tag"),
            to_attr="prefetched_tags",
        ),
        insight_serializer_alerts_prefetch(insight_path="insight"),
    ]


def tile_insights_context(tiles: Iterable[DashboardTile]) -> dict[str, Any]:
    """Serializer context that lets the insight serializer read the alerts of every tile's insight at once,
    rather than one insight per tile. A tile may serialize with a shallow copy of the context, so the shared
    cache must exist before the copies are made."""
    return {
        "insights_in_response": [tile.insight for tile in tiles if tile.insight is not None],
        "_shown_insight_alerts": {},
    }


def serialize_tile_with_context(tile, order: int, context: dict) -> tuple[int, dict]:
    """
    Serialize a single tile with error handling. Returns (order, tile_data) tuple.
    This function is designed to be thread-safe and used with ThreadPoolExecutor.
    """
    # Create a copy of context to avoid thread conflicts
    tile_context = context.copy()
    tile_context.update(
        {
            "dashboard_tile": tile,
            "order": order,
        }
    )

    if isinstance(tile.layouts, str):
        tile.layouts = json.loads(tile.layouts)

    try:
        tile_data: dict = DashboardTileSerializer(tile, many=False, context=tile_context).data
        return order, tile_data
    except Exception:
        if not tile.insight:
            raise
        logger.exception("Error serializing dashboard tile", tile_id=tile.id)
        try:
            tile_data = DashboardTileErrorSerializer(tile, context=tile_context).data
        except Exception:
            logger.exception("Error serializing dashboard tile error fallback", tile_id=tile.id)
            tile_data = {"id": tile.id}
        tile_data["error"] = {"type": DASHBOARD_TILE_ERROR_TYPE, "message": DASHBOARD_TILE_ERROR_MESSAGE}
        return order, tile_data


def _serialize_shared_tile(tile: DashboardTile, order: int, context: dict) -> DashboardQuerySharingTileEvent:
    _, data = serialize_tile_with_context(tile, order, context)
    return DashboardQuerySharingTileEvent(tile=cast(dict[str, JsonValue], data))


def _shared_tile_access_denied(tile_id: int) -> DashboardQuerySharingTileEvent:
    return DashboardQuerySharingTileEvent(tile={"id": tile_id, "error": {"type": "access_denied"}})


def _cached_tile_json(result: CachedTileResult) -> dict[str, Any]:
    data: dict[str, Any] = {"id": result.id, "status": result.status}
    if result.insight is not None:
        data["insight"] = result.insight
    return data


def serialize_tile_in_request_context(
    request_context: contextvars.Context, tile: DashboardTile, order: int, context: dict
) -> tuple[int, dict]:
    # A streamed response body runs after the middleware chain has returned, so the request's context variables,
    # the events table switch among them, reach a tile's queries only through a copy taken inside the view.
    return request_context.run(serialize_tile_with_context, tile, order, context)


class ReorderLayout(StrEnum):
    PRESERVE = "preserve"
    TWO_COLUMN = "two_column"
    THREE_COLUMN = "three_column"
    FULL_WIDTH = "full_width"


DEFAULT_REORDER_TILE_WIDTH = 6
DEFAULT_REORDER_TILE_HEIGHT = 5

# Tiles per row each fixed-grid mode forces. Every count divides DASHBOARD_GRID_COLUMN_COUNT, so all
# tiles get the same width and none straddles the right edge of the grid.
REORDER_LAYOUT_TILES_PER_ROW = {
    ReorderLayout.TWO_COLUMN: 2,
    ReorderLayout.THREE_COLUMN: 3,
    ReorderLayout.FULL_WIDTH: 1,
}


@frozen
class TileSize:
    width: int
    height: int


DEFAULT_REORDER_TILE_SIZE = TileSize(width=DEFAULT_REORDER_TILE_WIDTH, height=DEFAULT_REORDER_TILE_HEIGHT)


def _existing_sm_size(tile: DashboardTile, defaults: TileSize) -> TileSize:
    sm = (tile.layouts or {}).get("sm") if isinstance(tile.layouts, dict) else None
    if not isinstance(sm, dict):
        return defaults
    w, h = sm.get("w"), sm.get("h")
    return TileSize(
        width=w if isinstance(w, int) and w > 0 else defaults.width,
        height=h if isinstance(h, int) and h > 0 else defaults.height,
    )


def _apply_reorder_layout(
    tile_order: list[int],
    tile_map: dict[int, DashboardTile],
    layout_mode: ReorderLayout,
) -> None:
    """Repack tiles. ``preserve`` keeps each tile's existing w/h and reuses the lowest-segment
    greedy algorithm from ``products/dashboards/frontend/tileLayouts.ts``; the other modes overwrite w/h."""
    tiles_per_row = REORDER_LAYOUT_TILES_PER_ROW.get(layout_mode)
    if tiles_per_row is not None:
        tile_width = DASHBOARD_GRID_COLUMN_COUNT // tiles_per_row
        for index, tile_id in enumerate(tile_order):
            row, col = divmod(index, tiles_per_row)
            tile_map[tile_id].layouts = {
                "sm": {
                    "x": col * tile_width,
                    "y": row * DEFAULT_REORDER_TILE_HEIGHT,
                    "w": tile_width,
                    "h": DEFAULT_REORDER_TILE_HEIGHT,
                },
                "xs": {"x": 0, "y": index * DEFAULT_REORDER_TILE_HEIGHT, "w": 1, "h": DEFAULT_REORDER_TILE_HEIGHT},
            }
        return

    column_heights = [0] * DASHBOARD_GRID_COLUMN_COUNT
    xs_y = 0
    for tile_id in tile_order:
        tile = tile_map[tile_id]
        size = _existing_sm_size(tile, DEFAULT_REORDER_TILE_SIZE)
        w = max(1, min(size.width, DASHBOARD_GRID_COLUMN_COUNT))
        h = max(1, size.height)

        # x=0 is the baseline candidate; scan the remaining start positions for a lower segment top,
        # keeping the leftmost on ties (the loop only updates on a strictly lower top).
        best_x = 0
        best_y = max(column_heights[0:w])
        for x in range(1, DASHBOARD_GRID_COLUMN_COUNT - w + 1):
            segment_top = max(column_heights[x : x + w])
            if segment_top < best_y:
                best_x = x
                best_y = segment_top

        tile.layouts = {
            "sm": {"x": best_x, "y": best_y, "w": w, "h": h},
            "xs": {"x": 0, "y": xs_y, "w": 1, "h": h},
        }
        for k in range(best_x, best_x + w):
            column_heights[k] = best_y + h
        xs_y += h


class ReorderTilesRequestSerializer(serializers.Serializer):
    tile_order = serializers.ListField(
        child=serializers.IntegerField(),
        min_length=1,
        help_text="Array of tile IDs in the desired display order (top to bottom, left to right).",
    )
    layout = serializers.ChoiceField(
        choices=[mode.value for mode in ReorderLayout],
        default=ReorderLayout.PRESERVE.value,
        required=False,
        help_text=(
            "How to size tiles when reordering. 'preserve' (default) keeps each tile's existing width and height "
            "and only repacks positions in the new order. Use the other modes only when every tile should use the "
            "same size: 'two_column' makes every tile 6-wide × 5-tall, 'three_column' makes every tile 4-wide × "
            "5-tall, and 'full_width' makes every tile 12-wide × 5-tall."
        ),
    )


class CopyDashboardTileRequestSerializer(serializers.Serializer):
    fromDashboardId = serializers.IntegerField(help_text="Dashboard id the tile currently belongs to.")
    tileId = serializers.IntegerField(help_text="Dashboard tile id to copy.")


class CopyDashboardGroupRequestSerializer(serializers.Serializer):
    fromDashboardId = serializers.IntegerField(help_text="Dashboard id the group currently belongs to.")
    groupKey = serializers.CharField(max_length=MAX_GROUP_KEY_LENGTH, help_text="Key of the tile group to copy.")


class TileLayoutBoxSerializer(serializers.Serializer):
    x = serializers.IntegerField(required=False, help_text="Column position in the dashboard grid (0-indexed).")
    y = serializers.IntegerField(required=False, help_text="Row position in the dashboard grid (0-indexed).")
    w = serializers.IntegerField(
        required=False,
        help_text="Width in grid columns. The desktop grid is 12 columns wide.",
    )
    h = serializers.IntegerField(required=False, help_text="Height in grid rows.")


class TileLayoutsSerializer(serializers.Serializer):
    sm = TileLayoutBoxSerializer(
        required=False,
        help_text="Layout for the standard (desktop) breakpoint. The grid is 12 columns wide.",
    )
    xs = TileLayoutBoxSerializer(
        required=False,
        help_text="Layout for the small (mobile) breakpoint. The grid is 1 column wide.",
    )


class DashboardPatchTileLayoutBoxSerializer(TileLayoutBoxSerializer):
    x = serializers.IntegerField(
        min_value=0,
        max_value=DASHBOARD_GRID_COLUMN_COUNT - 1,
        help_text="Column position in the dashboard grid (0-indexed).",
    )
    y = serializers.IntegerField(min_value=0, help_text="Row position in the dashboard grid (0-indexed).")
    w = serializers.IntegerField(
        min_value=1,
        max_value=DASHBOARD_GRID_COLUMN_COUNT,
        help_text="Width in grid columns. The desktop grid is 12 columns wide.",
    )
    h = serializers.IntegerField(min_value=1, help_text="Height in grid rows.")

    def validate(self, attrs: dict[str, int]) -> dict[str, int]:
        if attrs["x"] + attrs["w"] > DASHBOARD_GRID_COLUMN_COUNT:
            raise serializers.ValidationError("The tile must fit within the 12-column dashboard grid.")
        return attrs


class DashboardPatchTileLayoutsSerializer(serializers.Serializer):
    sm = DashboardPatchTileLayoutBoxSerializer(
        required=False,
        help_text="Layout for the standard desktop breakpoint. The grid is 12 columns wide.",
    )
    xs = TileLayoutBoxSerializer(
        required=False,
        help_text="Optional layout for the small breakpoint.",
    )


class CreateTextTileRequestSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=["text", "image"],
        required=False,
        default="text",
        help_text="Tile type. Use image for a body with exactly one Markdown image. Defaults to text.",
    )
    body = serializers.CharField(
        min_length=1,
        max_length=4000,
        required=True,
        allow_blank=False,
        help_text=(
            "Markdown body for the dashboard tile. Text tiles support headings, lists, and inline formatting. "
            "Image tiles require exactly one Markdown image. Max 4000 characters."
        ),
        error_messages={
            "min_length": "Tile body cannot be empty",
            "max_length": "Tile body cannot exceed 4000 characters",
        },
    )
    agent_context = serializers.CharField(
        max_length=MAX_TEXT_TILE_AGENT_CONTEXT_LENGTH,
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text=AGENT_CONTEXT_HELP_TEXT,
        error_messages={"max_length": "Agent context cannot exceed 10000 characters"},
    )
    layouts = TileLayoutsSerializer(
        required=False,
        help_text=(
            "Optional grid layout per breakpoint. If omitted, the tile is placed at the bottom of the dashboard "
            "using the default size. Text tiles typically use a thin full-width banner (e.g. w=12, h=1)."
        ),
    )
    color = serializers.CharField(
        max_length=400,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Optional accent color name (e.g. 'blue', 'green', 'purple', 'black').",
        error_messages={"max_length": "Color cannot exceed 400 characters"},
    )


class UpdateTextTileRequestSerializer(serializers.Serializer):
    tile_id = serializers.IntegerField(
        required=True,
        help_text="ID of the dashboard tile to update. Use dashboard-get to look up tile IDs.",
    )
    body = serializers.CharField(
        min_length=1,
        max_length=4000,
        required=False,
        allow_null=False,
        allow_blank=False,
        help_text="New markdown body for the text tile. Omit to leave the body unchanged. Max 4000 characters.",
        error_messages={
            "min_length": "Text body cannot be empty",
            "max_length": "Text body cannot exceed 4000 characters",
        },
    )
    agent_context = serializers.CharField(
        max_length=MAX_TEXT_TILE_AGENT_CONTEXT_LENGTH,
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text=AGENT_CONTEXT_HELP_TEXT,
        error_messages={"max_length": "Agent context cannot exceed 10000 characters"},
    )
    layouts = TileLayoutsSerializer(
        required=False,
        help_text="New grid layout per breakpoint. Omit to leave the layout unchanged.",
    )
    color = serializers.CharField(
        max_length=400,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="New accent color name, empty string or null to clear. Omit to leave unchanged.",
        error_messages={"max_length": "Color cannot exceed 400 characters"},
    )


class AddInsightToDashboardRequestSerializer(serializers.Serializer):
    insight_id = serializers.IntegerField(
        help_text=(
            "ID of an existing insight to place on the dashboard. The insight must belong to the same "
            "environment as the dashboard. Adding an insight the dashboard already shows changes nothing, and "
            "adding one that was removed from the dashboard restores its tile."
        ),
    )


class DeleteTileRequestSerializer(serializers.Serializer):
    tile_id = serializers.IntegerField(
        required=True,
        help_text="ID of the dashboard tile to delete. Use dashboard-get to look up tile IDs.",
    )


class MoveTileTileSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=True, help_text="Dashboard tile ID to move.")


class MoveTileRequestSerializer(serializers.Serializer):
    to_dashboard = serializers.IntegerField(required=True, help_text="Destination dashboard ID.")
    tile = MoveTileTileSerializer(required=True, help_text="Tile to move, identified by its dashboard tile ID.")


class DashboardWidgetCoreRequestSerializer(serializers.Serializer):
    widget_type = serializers.ChoiceField(
        choices=sorted(EXPECTED_WIDGET_TYPES),
        help_text=WIDGET_TYPE_API_HELP,
    )
    config = DashboardWidgetConfigField(
        required=False,
        help_text=(
            "Widget-specific configuration. Shape depends on widget_type; "
            "see dashboard-widget-catalog-list for per-type config_schema documentation. "
            f"Supported types: {', '.join(sorted(EXPECTED_WIDGET_TYPES))}."
        ),
    )
    name = serializers.CharField(
        max_length=400,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Optional custom display name for the widget tile.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional markdown description shown when show_description is enabled.",
    )


class AddDashboardWidgetRequestSerializer(DashboardWidgetCoreRequestSerializer):
    config = DashboardWidgetConfigField(
        help_text=(
            "Widget-specific configuration. Shape depends on widget_type; "
            "see dashboard-widget-catalog-list for per-type config_schema documentation. "
            f"Supported types: {', '.join(sorted(EXPECTED_WIDGET_TYPES))}."
        ),
    )
    layouts = TileLayoutsSerializer(
        required=False,
        help_text="Optional react-grid-layout positions keyed by breakpoint (sm, xs).",
    )
    show_description = serializers.BooleanField(
        required=False,
        help_text="Whether to show the description on the dashboard tile.",
    )


class DashboardPatchWidgetSerializer(DashboardWidgetCoreRequestSerializer):
    widget_type = serializers.ChoiceField(
        choices=sorted(EXPECTED_WIDGET_TYPES),
        required=False,
        help_text=WIDGET_TYPE_API_HELP,
    )
    id = serializers.UUIDField(
        required=False,
        help_text="Existing widget row ID when updating a widget tile via dashboard PATCH.",
    )


class AddDashboardWidgetsBatchRequestSerializer(serializers.Serializer):
    widgets = serializers.ListField(
        child=AddDashboardWidgetRequestSerializer(),
        min_length=1,
        max_length=MAX_WIDGETS_BATCH_SIZE,
        help_text=(
            f"Widget tiles to add atomically (1–{MAX_WIDGETS_BATCH_SIZE}). Use a single-element list to add one widget."
        ),
    )


class AddDashboardWidgetsBatchRequestOpenApiSerializer(serializers.Serializer):
    """OpenAPI-only batch-add schema with widget_type-discriminated config shapes for agents."""

    widgets = serializers.ListField(
        child=AddDashboardWidgetRequestOpenApi,
        min_length=1,
        max_length=MAX_WIDGETS_BATCH_SIZE,
        help_text=f"{WIDGET_BATCH_ADD_OPENAPI_HELP} (1–{MAX_WIDGETS_BATCH_SIZE} per request).",
    )


class UpdateWidgetRequestSerializer(serializers.Serializer):
    tile_id = serializers.IntegerField(
        required=True,
        help_text="ID of the widget tile to update. Use dashboard-get to look up widget tile IDs.",
    )
    widget_type = serializers.ChoiceField(
        choices=sorted(EXPECTED_WIDGET_TYPES),
        required=False,
        help_text=f"{WIDGET_TYPE_API_HELP} Immutable; provide only to pick the config shape.",
    )
    config = DashboardWidgetConfigField(
        required=False,
        help_text=(
            "New widget configuration. Shape depends on the tile's widget_type; see "
            "dashboard-widget-catalog-list for per-type config_schema. Omit to leave unchanged."
        ),
    )
    name = serializers.CharField(
        max_length=400,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="New display name for the widget tile. Empty string or null clears it; omit to leave unchanged.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="New markdown description for the widget. Omit to leave unchanged.",
    )


class UpdateDashboardWidgetsBatchRequestSerializer(serializers.Serializer):
    widgets = serializers.ListField(
        child=UpdateWidgetRequestSerializer(),
        min_length=1,
        max_length=MAX_WIDGETS_BATCH_SIZE,
        help_text=(
            f"Widget tiles to update atomically (1–{MAX_WIDGETS_BATCH_SIZE}), each identified by its tile_id. "
            "Use a single-element list to update one widget."
        ),
    )


class UpdateDashboardWidgetsBatchRequestOpenApiSerializer(serializers.Serializer):
    """OpenAPI-only batch-update schema with widget_type-discriminated config shapes for agents."""

    widgets = serializers.ListField(
        child=UpdateDashboardWidgetRequestOpenApi,
        min_length=1,
        max_length=MAX_WIDGETS_BATCH_SIZE,
        help_text=(
            "Widget tiles to update atomically, each identified by its tile_id. config shape is per widget_type; "
            f"see dashboard-widget-catalog-list for per-type config_schema (1–{MAX_WIDGETS_BATCH_SIZE} per request)."
        ),
    )


class DashboardBulkDeleteRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        max_length=100,
        help_text="Dashboard IDs to soft-delete. At most 100 IDs per request.",
    )

    delete_insights = serializers.BooleanField(
        default=False,
        help_text="Also delete insights that have no remaining dashboard after deletion. Defaults to false.",
    )


class DashboardBulkDeleteSkippedSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="ID of the dashboard that was skipped.")
    reason = serializers.CharField(help_text="Reason the dashboard was skipped.")


class DashboardBulkDeleteResponseSerializer(serializers.Serializer):
    deleted = serializers.ListField(
        child=serializers.IntegerField(), help_text="IDs of dashboards that were soft-deleted."
    )
    skipped = DashboardBulkDeleteSkippedSerializer(many=True, help_text="Dashboards that were not deleted.")
    skipped_insights = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="IDs of insights kept despite `delete_insights` because you can't edit them.",
    )


class CanEditDashboard(BasePermission):
    message = "You don't have edit permissions for this dashboard."

    def has_object_permission(self, request: Request, view, dashboard) -> bool:
        if request.method in SAFE_METHODS:
            return True
        return bool(view.user_access_control.check_access_level_for_object(dashboard, "editor"))


def _hide_extra_details(context: dict[str, Any], representation: dict[str, Any]) -> None:
    """Drop authorship details, which carry the name and email of a teammate, when the caller
    can't see them anyway — a shared dashboard, or `hideExtraDetails` on the sharing config."""
    if not context.get("hide_extra_details", False):
        return
    for field in ("created_by", "last_modified_by", "created_at", "last_modified_at"):
        representation.pop(field, None)


class TextSerializer(serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True)
    last_modified_by = UserBasicSerializer(read_only=True)
    body = serializers.CharField(
        max_length=4000,
        required=False,
        allow_blank=True,
        allow_null=True,
        error_messages={"max_length": "Text body cannot exceed 4000 characters"},
    )
    agent_context = serializers.CharField(
        max_length=MAX_TEXT_TILE_AGENT_CONTEXT_LENGTH,
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text=AGENT_CONTEXT_HELP_TEXT,
        error_messages={"max_length": "Agent context cannot exceed 10000 characters"},
    )
    dashboard_tiles = DashboardTileBasicSerializer(many=True, read_only=True)

    class Meta:
        model = Text
        fields = "__all__"
        read_only_fields = ["id", "created_by", "last_modified_by", "last_modified_at"]

    def to_representation(self, instance: Text) -> dict[str, Any]:
        representation = super().to_representation(instance)
        if self.context.get("is_shared"):
            representation.pop("agent_context", None)
        else:
            get_team = self.context.get("get_team")
            team = get_team() if callable(get_team) else instance.team
            if not team.organization.is_ai_data_processing_approved:
                representation.pop("agent_context", None)
        _hide_extra_details(self.context, representation)
        return representation


class ButtonTileSerializer(serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True)
    last_modified_by = UserBasicSerializer(read_only=True)
    url = serializers.CharField(
        max_length=2000,
        error_messages={"max_length": "Button URL cannot exceed 2000 characters"},
    )
    text = serializers.CharField(
        max_length=200,
        error_messages={"max_length": "Button text cannot exceed 200 characters"},
    )
    placement = serializers.ChoiceField(choices=["left", "right"], default="left")
    dashboard_tiles = DashboardTileBasicSerializer(many=True, read_only=True)

    class Meta:
        model = ButtonTile
        fields = "__all__"
        read_only_fields = ["id", "created_by", "last_modified_by", "last_modified_at"]

    def to_representation(self, instance: ButtonTile) -> dict[str, Any]:
        representation = super().to_representation(instance)
        _hide_extra_details(self.context, representation)
        return representation

    def validate_url(self, value: str) -> str:
        if value.startswith("/"):
            if not re.match(r"^/[a-zA-Z0-9._~:/?#\[\]@!$&'()*+,;=%-]*$", value):
                raise serializers.ValidationError("Pathname must start with / and contain valid URL path characters")
        else:
            validator = URLValidator(schemes=["http", "https"])
            try:
                validator(value)
            except Exception:
                raise serializers.ValidationError("Must be a valid URL or a pathname starting with /")
        return value


class DashboardWidgetSerializer(serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True)
    last_modified_by = UserBasicSerializer(read_only=True)
    widget_type = serializers.CharField(
        max_length=64,
        help_text="Widget type identifier from the dashboard widget catalog.",
    )
    name = serializers.CharField(
        max_length=400,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Optional custom display name for this widget tile. Falls back to the widget catalog label when unset.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional markdown description shown on the dashboard tile when enabled.",
    )
    config = DashboardWidgetConfigField(
        required=False,
        help_text="Widget-specific configuration JSON for this widget type.",
    )
    dashboard_tiles = DashboardTileBasicSerializer(many=True, read_only=True)

    class Meta:
        model = DashboardWidget
        fields = "__all__"
        read_only_fields = ["id", "created_by", "last_modified_by", "last_modified_at"]


class SharedDashboardWidgetMetadataSerializer(serializers.ModelSerializer):
    """Tile header metadata for shared dashboards — no user fields or live query results."""

    widget_type = serializers.CharField(
        max_length=64,
        help_text="Widget type identifier from the dashboard widget catalog.",
    )
    name = serializers.CharField(
        max_length=400,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Optional custom display name for this widget tile. Falls back to the widget catalog label when unset.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional markdown description shown on the dashboard tile when enabled.",
    )
    config = serializers.SerializerMethodField(help_text="Public-safe configuration for this widget type.")

    class Meta:
        model = DashboardWidget
        fields = ["id", "widget_type", "name", "description", "config"]
        read_only_fields = ["id", "widget_type", "name", "description", "config"]

    @extend_schema_field(DashboardWidgetConfigField(required=False))
    def get_config(self, widget: DashboardWidget) -> dict[str, Any]:
        return public_widget_config(widget_type=widget.widget_type, config=widget.config)


class DashboardTileSerializer(serializers.ModelSerializer):
    id: serializers.IntegerField = serializers.IntegerField(required=False)
    insight: InsightBasicSerializer = InsightSerializer()
    text = TextSerializer()
    button_tile = ButtonTileSerializer()
    widget = DashboardWidgetSerializer(required=False, allow_null=True)

    class Meta:
        model = DashboardTile
        exclude = [
            "dashboard",
            "deleted",
            "filters_hash",
            "last_refresh",
            "refreshing",
            "refresh_attempt",
            # Denormalization for HogQL printing; combined with depth=1, leaving it
            # in expands `team` into a full nested Team dict on every tile response.
            "team",
        ]
        read_only_fields = ["id", "insight"]
        depth = 1

    @tracer.start_as_current_span("DashboardTileSerializer.to_representation")
    def to_representation(self, instance: DashboardTile):
        representation = super().to_representation(instance)

        if self.context.get("is_shared") and instance.widget_id is not None:
            representation["widget"] = SharedDashboardWidgetMetadataSerializer(
                instance.widget, context=self.context
            ).data

        representation["order"] = self.context.get("order", None)

        insight_representation = representation["insight"] or {}  # May be missing for text tiles
        representation["last_refresh"] = insight_representation.get("last_refresh", None)
        representation["is_cached"] = insight_representation.get("is_cached", False)

        return representation


class DashboardTileErrorSerializer(DashboardTileSerializer):
    insight = InsightBasicSerializer()

    def to_representation(self, instance: DashboardTile):
        representation = super().to_representation(instance)

        insight = instance.insight
        if insight is not None and self.context.get("dashboard"):
            insight_representation = representation.get("insight") or {}
            user_access_level = insight_representation.get("user_access_level")
            if user_access_level and not access_level_satisfied_for_resource("insight", user_access_level, "viewer"):
                representation["insight"] = {
                    "id": insight.id,
                    "short_id": insight.short_id,
                    "user_access_level": user_access_level,
                }

        # InsightBasicSerializer ignores `hide_extra_details`, so strip authorship here too, otherwise
        # a tile that errors on a shared dashboard leaks its insight's creator name and email.
        if isinstance(representation.get("insight"), dict):
            _hide_extra_details(self.context, representation["insight"])

        return representation


class InsightResultSerializer(InsightSerializer):
    """InsightSerializer restricted to identifiers, the result, and the warnings about that result."""

    class Meta:
        model = Insight
        fields = [
            "id",
            "short_id",
            "name",
            "derived_name",
            "result",
            "warnings",
            "user_access_level",
        ]
        read_only_fields = fields

    def to_representation(self, instance: Insight):
        # Skip InsightSerializer.to_representation which references fields
        # (dashboard_tiles, dashboards, etc.) we've excluded from this narrow serializer,
        # but keep its dashboard-context access check so a restricted insight never renders a result.
        if self.context.get("dashboard"):
            user_access_level = self._insight_access_level(instance)
            if user_access_level and not access_level_satisfied_for_resource("insight", user_access_level, "viewer"):
                return {
                    "id": instance.id,
                    "short_id": instance.short_id,
                    "user_access_level": user_access_level,
                }
        return serializers.ModelSerializer.to_representation(self, instance)

    def get_user_access_level(self, insight: Insight) -> Optional[str]:  # type: ignore[override]  # narrows the mixin's Model — DRF always dispatches with this serializer's instance
        return self._insight_access_level(insight)

    def _insight_access_level(self, insight: Insight) -> Optional[AccessControlLevel]:
        user_access_control = self.user_access_control
        if user_access_control is None:
            return None
        # Dashboards are project-wide, so the insight can belong to a sibling environment whose own rules decide.
        return user_access_control.for_team_ids([insight.team_id])[insight.team_id].get_user_access_level(insight)


class InsightResultSerializerExtension(OpenApiSerializerExtension):
    target_class = "products.dashboards.backend.presentation.views.dashboard.InsightResultSerializer"

    def map_serializer(self, auto_schema: AutoSchema, direction: Direction) -> dict[str, Any]:
        schema: dict[str, Any] = auto_schema._map_serializer(self.target, direction, bypass_extensions=True)
        required = schema.get("required")
        if isinstance(required, list):
            # A restricted insight and a "Not run" budget marker each carry only some of the fields.
            schema["required"] = [name for name in required if name in {"id", "short_id"}]
        return schema


class DashboardTileResultSerializer(DashboardTileSerializer):
    """DashboardTileSerializer restricted to tile id + insight result fields."""

    insight = InsightResultSerializer()

    class Meta:
        model = DashboardTile
        fields = ["id", "insight"]
        read_only_fields = ["id", "insight"]


class RunInsightsResponseSerializer(serializers.Serializer):
    results = DashboardTileResultSerializer(
        many=True,
        help_text="Results for each insight tile on the dashboard.",
    )


class CachedTileInsightResultSerializer(InsightSerializer):
    """The result fields of an insight tile, without the insight's own metadata.

    Results come from `InsightSerializer.insight_result`, the same computation as the per-tile insight
    endpoint, so the cache key, dashboard and tile filters, variables and access restrictions match it.
    """

    class Meta:
        model = InsightSerializer.Meta.model
        fields = [
            "id",
            "result",
            "hasMore",
            "columns",
            "types",
            "timezone",
            "last_refresh",
            "cache_target_age",
            "next_allowed_client_refresh",
            "is_cached",
            "query_status",
            "resolved_date_range",
            "resolved_compare_date_range",
            "action_names",
            "warnings",
            "query_scan",
            "query",
        ]
        read_only_fields = fields

    def to_representation(self, instance: Insight) -> dict[str, Any]:
        # InsightSerializer.to_representation reads fields this serializer drops.
        # The view checks insight access before any tile reaches this serializer.
        # The per-tile endpoint's `query` field maps stale variable IDs to current ones in place before the
        # result is computed. Here `query` renders after `result`, so map them first to read the same entry.
        if isinstance(instance.query, dict):
            self._query_variables_mapping(instance.query)
        representation = serializers.ModelSerializer.to_representation(self, instance)
        # The query the result was computed with, so a client that swaps in this result renders it with the same filters.
        representation["query"] = self.effective_query(instance)
        return representation

    def plan_tile_query(self, insight: Insight) -> PlannedQuery | None:
        """The query `to_representation` runs for the tile in context, planned with the same variable mapping."""
        if isinstance(insight.query, dict):
            self._query_variables_mapping(insight.query)
        return self.plan_query(insight)

    @memoize_last_call
    def insight_result(self, insight: Insight) -> InsightResult:
        tile = self.context.get("dashboard_tile")
        planned = self.context.get("planned_queries", {}).get(tile.id) if tile is not None else None
        if planned is None:
            return super().insight_result(insight)
        return self.planned_insight_result(insight, planned)


class CachedTileResultSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Dashboard tile ID.")
    status = serializers.ChoiceField(
        choices=CachedTileStatus.choices,
        help_text=(
            "'hit' carries the cached result in `insight`, even when it is older than its target age. "
            "'miss' means nothing usable is cached, so load the tile through the insight endpoint. "
            "'forbidden' means the caller can't view the tile's insight. "
            "'not_found' means the ID isn't an insight tile on this dashboard."
        ),
    )
    insight = CachedTileInsightResultSerializer(
        required=False, help_text="The cached result. Present only when status is 'hit'."
    )
    format = serializers.ChoiceField(
        choices=ResultFormat.choices,
        required=False,
        help_text=(
            "Present on a hit when the request asks for `format=frames`. 'frames' means `frames` replaces "
            "`insight.result`. 'result' means the tile's kind has no frames yet, so `insight.result` is unchanged."
        ),
    )
    frames = FrameSerializer(
        many=True, required=False, help_text="Chart-ready frames, one per series. Present when format is 'frames'."
    )


class CachedTilesResponseSerializer(serializers.Serializer):
    results = CachedTileResultSerializer(many=True, help_text="One entry per requested tile ID, in request order.")


class DashboardStreamCachedTileSerializer(CachedTileResultSerializer):
    stale = serializers.BooleanField(
        required=False, help_text="Present on hits: whether the cached result is past its target age."
    )


class DashboardQuerySharingEventSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="SSE event type: cached, tile, complete, or error.")
    tiles = DashboardStreamCachedTileSerializer(
        many=True,
        required=False,
        help_text="On the cached event: every requested tile's cached result, in request order.",
    )
    pending = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        help_text="On the cached event: the tiles that will each get a tile event, in compute order.",
    )
    tile = DashboardTileSerializer(required=False, help_text="Independently completed dashboard tile.")
    debug = DashboardSharingDebugSerializer(required=False, help_text="Present only when debug is requested.")


class DashboardWidgetRunResultSerializer(serializers.Serializer):
    tile_id = serializers.IntegerField(help_text="Dashboard tile ID for this widget result.")
    widget_type = serializers.CharField(
        allow_null=True,
        help_text="Widget type identifier, or null when the tile was not found.",
    )
    result = serializers.JSONField(
        allow_null=True,
        help_text=(
            "Live widget query result payload. List widgets return results (array), limit (configured page size), "
            "hasMore (boolean), totalCount (matching rows for current filters), totalCountCapped (true when totalCount "
            "hit the widget max and more may exist), and optional offset/nextOffset. error_tracking_list results are "
            "issue summaries; session_replay_list results are recording metadata."
        ),
    )
    error = serializers.CharField(
        allow_null=True,
        help_text="Error message when the widget could not be run.",
    )


class RunWidgetsResponseSerializer(serializers.Serializer):
    results = DashboardWidgetRunResultSerializer(
        many=True,
        help_text="Per-tile widget run results.",
    )


class AddDashboardWidgetsBatchResponseSerializer(serializers.Serializer):
    tiles = DashboardTileSerializer(
        many=True,
        help_text="Created dashboard widget tiles in request order.",
    )


class UpdateDashboardWidgetsBatchResponseSerializer(serializers.Serializer):
    tiles = DashboardTileSerializer(
        many=True,
        help_text="Updated dashboard widget tiles in request order.",
    )


class DashboardBasicSerializer(
    SearchMatchTypeSerializerMixin,
    TaggedItemSerializerMixin,
    serializers.ModelSerializer,
    UserPermissionsSerializerMixin,
    UserAccessControlSerializerMixin,
):
    created_by = UserBasicSerializer(read_only=True)
    is_shared = serializers.BooleanField(source="is_sharing_enabled", read_only=True, required=False)
    last_viewed_at = serializers.DateTimeField(read_only=True, required=False, allow_null=True)
    folder = serializers.SerializerMethodField(
        help_text=(
            "Path of the project-tree folder this dashboard is filed under in the file system, "
            "e.g. 'Unfiled/Dashboards'. An empty string means the project root; null means the "
            "dashboard has no file system entry. The dashboard's own name is not part of the path."
        ),
    )
    file_system_id = serializers.SerializerMethodField(
        help_text=(
            "Id of this dashboard's file system entry, or null when it has none. Together with "
            "`file_system_path` this is everything a caller needs to move the dashboard between "
            "folders, so a list page does not have to look the entry up separately."
        ),
    )
    file_system_path = serializers.SerializerMethodField(
        help_text=(
            "Full path of this dashboard's file system entry, e.g. 'Unfiled/Dashboards/Revenue'. "
            "Unlike `folder` this keeps the dashboard's own name as the last segment, which is what "
            "a move needs in order to compute the destination path. Null when it has no entry."
        ),
    )

    class Meta:
        model = Dashboard
        fields = [
            "id",
            "name",
            "description",
            "pinned",
            "created_at",
            "created_by",
            "last_accessed_at",
            "last_viewed_at",
            "folder",
            "file_system_id",
            "file_system_path",
            "is_shared",
            "deleted",
            "creation_mode",
            "tags",
            "user_access_level",
            "last_refresh",
            "team_id",
            "search_match_type",
        ]
        read_only_fields = fields
        extra_kwargs = {
            "name": {"help_text": "Name of the dashboard."},
            "description": {
                "help_text": (
                    "Short note for people who open the dashboard. Say what it shows in one or two sentences, "
                    "about 30 words. Leave it empty when the name already says it. Do not write how it was built or changed."
                )
            },
            "pinned": {"help_text": "Whether the dashboard is pinned to the top of the list."},
        }

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_folder(self, dashboard: Dashboard) -> str | None:
        # Don't expose the project-tree location to anonymous viewers of a publicly shared dashboard,
        # because the folder name can encode internal organisational structure.
        if self.context.get("is_shared"):
            return None
        # `_folder_path` is annotated on DashboardsViewSet.dangerously_get_queryset (all actions).
        # The file system path's last segment is the dashboard's own name; the folder is everything above it.
        entry = filed_entry(dashboard)
        return join_path(split_path(entry.path)[:-1]) if entry else None

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_file_system_id(self, dashboard: Dashboard) -> str | None:
        if self.context.get("is_shared"):
            return None
        entry = filed_entry(dashboard)
        return entry.id if entry else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_file_system_path(self, dashboard: Dashboard) -> str | None:
        # The path carries every folder above the dashboard, so it withholds for the same reason `folder`
        # does: an anonymous viewer of a public dashboard must not learn the internal folder structure.
        if self.context.get("is_shared"):
            return None
        entry = filed_entry(dashboard)
        return entry.path if entry else None


class DashboardCustomizationSerializer(serializers.Serializer):
    tile_spacing = serializers.ChoiceField(
        choices=tuple(DASHBOARD_GRID_SPACING_GAPS),
        required=False,
        help_text="Named tile density preset.",
    )
    layout_compaction = serializers.ChoiceField(
        choices=DASHBOARD_GRID_COMPACTION_MODES,
        required=False,
        help_text=(
            "How tiles rearrange after a move or resize. vertical stacks tiles upward, horizontal stacks tiles "
            "to the left, and stable preserves positions while moving colliding tiles."
        ),
    )
    group_display = serializers.ChoiceField(
        choices=DASHBOARD_TILE_GROUP_DISPLAY_MODES,
        required=False,
        help_text=(
            "How tile groups show. sections shows each group as a band that opens and closes. tabs shows one "
            "group at a time, and tiles outside any group get their own first tab."
        ),
    )
    groups = serializers.DictField(
        child=DashboardTileGroupSerializer(),
        required=False,
        help_text=GROUPS_HELP_TEXT,
    )
    group_titles = serializers.DictField(
        child=serializers.CharField(max_length=MAX_GROUP_TITLE_LENGTH),
        required=False,
        help_text=GROUP_TITLES_HELP_TEXT,
    )


class BreakdownColorsField(serializers.ListField):
    # The child serializer decides whether an entry is valid, but it does not decide what gets
    # stored or returned. It rewrites an entry rather than describing it: it drops a key it does not
    # declare and adds a null for a declared key the entry omits. So both directions validate the
    # entries and then use them as given.
    #
    # This matters in both directions because the dashboard saves the whole color list back. Letting
    # the child shape a write would drop a key the frontend persists before this serializer learns
    # about it, and the loss would only surface as colors disappearing after a later save.
    #
    # The write validates through an unbound list, not through `self.child`. DRF resolves `required`
    # against the root serializer's partial flag, and a dashboard PATCH is partial, so a bound child
    # skips a missing key instead of failing it, and this field would store the entry as given. An
    # unbound list is its own root, so the required keys hold on a PATCH too.
    def to_internal_value(self, data: Any) -> Any:
        serializers.ListField(child=BreakdownColorConfigSerializer()).to_internal_value(data)
        return data

    def to_representation(self, data: Any) -> Any:
        return data


class DashboardMetadataSerializer(DashboardBasicSerializer):
    filters = serializers.SerializerMethodField()
    variables = serializers.SerializerMethodField()
    created_by = UserBasicSerializer(read_only=True)
    is_shared = serializers.BooleanField(source="is_sharing_enabled", read_only=True, required=False)
    breakdown_colors = BreakdownColorsField(
        child=BreakdownColorConfigSerializer(),
        required=False,
        allow_null=True,
        help_text=(
            "Colors pinned to specific breakdown values across the dashboard's tiles. "
            "A list of entries, not an object keyed by breakdown value. Send an empty list to clear them."
        ),
    )
    data_color_theme_id = serializers.IntegerField(
        required=False, allow_null=True, help_text="ID of the color theme used for chart visualizations."
    )
    quick_filter_ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
        help_text="List of quick filter IDs associated with this dashboard",
    )
    customization = serializers.SerializerMethodField(help_text="Dashboard display settings.")
    grid_spacing = serializers.ChoiceField(
        choices=tuple(DASHBOARD_GRID_SPACING_GAPS),
        required=False,
        write_only=True,
        help_text="Named tile density preset. Use tight, condensed, standard, relaxed, or wide.",
    )
    layout_compaction = serializers.ChoiceField(
        choices=DASHBOARD_GRID_COMPACTION_MODES,
        required=False,
        write_only=True,
        help_text=(
            "How tiles rearrange after a move or resize. vertical stacks tiles upward, horizontal stacks tiles "
            "to the left, and stable preserves positions while moving colliding tiles."
        ),
    )
    group_display = serializers.ChoiceField(
        choices=DASHBOARD_TILE_GROUP_DISPLAY_MODES,
        required=False,
        write_only=True,
        help_text=(
            "How tile groups show. sections shows each group as a band that opens and closes. tabs shows one "
            "group at a time, and tiles outside any group get their own first tab."
        ),
    )
    groups = _GroupDictField(
        child=DashboardTileGroupSerializer(),
        required=False,
        allow_null=True,
        write_only=True,
        help_text=GROUPS_HELP_TEXT,
    )
    group_titles = _GroupDictField(
        child=serializers.CharField(max_length=MAX_GROUP_TITLE_LENGTH),
        required=False,
        allow_null=True,
        write_only=True,
        help_text=GROUP_TITLES_HELP_TEXT,
    )
    persisted_filters = serializers.SerializerMethodField()
    persisted_variables = serializers.SerializerMethodField()

    class Meta:
        model = Dashboard
        fields = DASHBOARD_SHARED_FIELDS
        read_only_fields = [
            "creation_mode",
            "is_shared",
            "user_access_level",
            "last_accessed_at",
        ]

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if "groups" in attrs and "group_titles" in attrs:
            raise serializers.ValidationError({"groups": "Send groups or group_titles, not both."})
        return super().validate(attrs)

    def validate_groups(self, value: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]] | None:
        if value is None:
            return None
        with _customization_rejected_as_400():
            groups: dict[str, Any] = validated_group_keys(value)
        return {key: without_default_settings(group) for key, group in groups.items()}

    def validate_group_titles(self, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        with _customization_rejected_as_400():
            titles: dict[str, Any] = validated_group_keys(value)
        return titles

    def get_filters(self, dashboard: Dashboard) -> dict:
        request = self.context.get("request")
        is_shared = self.context.get("is_shared", False)
        return filters_override_requested_by_client(request, dashboard, is_shared=is_shared)

    @extend_schema_field(DashboardCustomizationSerializer)
    def get_customization(self, dashboard: Dashboard) -> dict[str, Any]:
        result: dict[str, Any] = stored_customization(dashboard.customization)
        groups = result.get("groups", {})
        if groups:
            result["groups"] = {key: {**DASHBOARD_TILE_GROUP_DEFAULTS, **group} for key, group in groups.items()}
        titles = {key: group["title"] for key, group in groups.items() if "title" in group}
        if titles:
            result["group_titles"] = titles
        return result

    def get_variables(self, dashboard: Dashboard) -> dict | None:
        request = self.context.get("request")
        is_shared = self.context.get("is_shared", False)
        return variables_override_requested_by_client(
            request, dashboard, list(self.context["insight_variables"]), is_shared=is_shared
        )

    def get_persisted_filters(self, dashboard: Dashboard) -> dict | None:
        return dashboard.filters if dashboard.filters else None

    def get_persisted_variables(self, dashboard: Dashboard) -> dict | None:
        return dashboard.variables if dashboard.variables else None

    def to_representation(self, instance: Dashboard) -> ReturnDict:
        ret = super().to_representation(instance)
        if ret.get("quick_filter_ids") is None:
            ret["quick_filter_ids"] = []
        _hide_extra_details(self.context, ret)
        return ret

    def _filter_out_non_existing_quick_filter_ids(self, quick_filter_ids: list[str], team_id: int) -> list[str]:
        existing_quick_filter_ids = {
            str(uid)
            for uid in QuickFilter.objects.filter(team_id=team_id, id__in=quick_filter_ids).values_list("id", flat=True)
        }
        return [qf_id for qf_id in quick_filter_ids if qf_id in existing_quick_filter_ids]

    def validate_quick_filter_ids(self, value: list[str] | None) -> list[str]:
        if not value:
            return []

        normalized = []
        for v in value:
            try:
                normalized.append(str(uuid.UUID(v)))
            except ValueError:
                raise serializers.ValidationError(f"Invalid UUID: {v}")

        valid_ids = self._filter_out_non_existing_quick_filter_ids(normalized, self.context["get_team"]().id)
        if len(valid_ids) != len(normalized):
            missing = [v for v in normalized if v not in valid_ids]
            raise serializers.ValidationError(f"Quick filters not found: {', '.join(missing)}")

        return normalized


def _count_active_widget_tiles(dashboard: Dashboard) -> int:
    return dashboard.tiles.filter(widget_id__isnull=False).exclude(deleted=True).count()


def _check_dashboard_widget_count_limit(*, dashboard: Dashboard, user: User) -> None:
    check_count_limit(
        team=dashboard.team,
        key=LimitKey.MAX_WIDGETS_PER_DASHBOARD,
        current_count=_count_active_widget_tiles(dashboard),
        user=user,
    )


def _tile_type_and_widget_type(tile: DashboardTile) -> tuple[str, str | None]:
    if tile.text_id is not None:
        return "text", None
    if tile.button_tile_id is not None:
        return "button", None
    if tile.widget_id is not None:
        widget_type = tile.widget.widget_type if tile.widget is not None else None
        return "widget", widget_type
    if tile.insight_id is not None:
        return "insight", None
    raise ValueError("Dashboard tile has no related content for analytics")


def _copy_text_if_shared(tile: DashboardTile) -> Text:
    # Locks the tile against a concurrent `copy_to_dashboard` adding a second reference to this
    # text, so the sharing check below can't race a duplication that hasn't committed yet.
    tile = DashboardTile.objects.select_for_update(of=("self",)).get(pk=tile.pk, dashboard_id=tile.dashboard_id)
    text = cast(Text, tile.text)
    is_shared = DashboardTile.objects_including_soft_deleted.filter(text_id=text.id).exclude(id=tile.id).exists()
    # A tile moved to another team's dashboard (`move_tile`) keeps its text reference, so a
    # sole reference can still belong to a different team than the tile.
    if not is_shared and text.team_id == tile.team_id:
        return text

    text_copy = Text.objects.create(
        body=text.body,
        agent_context=text.agent_context,
        created_by_id=text.created_by_id,
        last_modified_at=text.last_modified_at,
        last_modified_by_id=text.last_modified_by_id,
        team_id=tile.team_id,
    )
    tile.text = text_copy
    tile.save(update_fields=["text"])
    return text_copy


def _copy_button_if_shared(tile: DashboardTile) -> ButtonTile:
    tile = DashboardTile.objects.select_for_update(of=("self",)).get(pk=tile.pk, dashboard_id=tile.dashboard_id)
    button = cast(ButtonTile, tile.button_tile)
    is_shared = (
        DashboardTile.objects_including_soft_deleted.filter(button_tile_id=button.id).exclude(id=tile.id).exists()
    )
    if not is_shared and button.team_id == tile.team_id:
        return button

    button_copy = ButtonTile.objects.create(
        url=button.url,
        text=button.text,
        placement=button.placement,
        style=button.style,
        created_by_id=button.created_by_id,
        last_modified_at=button.last_modified_at,
        last_modified_by_id=button.last_modified_by_id,
        team_id=tile.team_id,
    )
    tile.button_tile = button_copy
    tile.save(update_fields=["button_tile"])
    return button_copy


def _report_dashboard_tile_added(
    *,
    user: User,
    dashboard: Dashboard,
    tile_type: str,
    request: Request | None = None,
    widget_type: str | None = None,
    tile: DashboardTile | None = None,
    insight: Insight | None = None,
) -> None:
    properties: dict[str, Any] = {
        "tile_type": tile_type,
        "insight_type": get_insight_type(insight) if insight is not None else None,
        "dashboard_id": dashboard.id,
    }
    if widget_type is not None:
        properties["widget_type"] = widget_type

    report_user_action(
        user,
        "dashboard tile added",
        properties,
        team=dashboard.team,
        request=request,
    )

    if widget_type is None:
        return

    widget_properties: dict[str, Any] = {
        "widget_type": widget_type,
        "dashboard_id": dashboard.id,
        "dashboard_widget_count": _count_active_widget_tiles(dashboard),
    }
    feature_enabled = widget_feature_enabled(widget_type=widget_type, team=dashboard.team)
    if feature_enabled is not None:
        # False means the user lands on the widget's setup/custom view rather than real data.
        widget_properties["feature_enabled"] = feature_enabled
    if tile is not None:
        widget_properties["tile_id"] = tile.id
        if tile.widget_id is not None:
            widget_properties["widget_id"] = str(tile.widget_id)

    report_user_action(
        user,
        "dashboard widget added",
        widget_properties,
        team=dashboard.team,
        request=request,
    )


def _insight_dashboard_refs(insight: Insight) -> list[dict[str, Any]]:
    """The dashboards an insight's live tiles sit on, in the shape the insight activity log records them."""
    return [
        {"id": dashboard_id, "name": name}
        for dashboard_id, name in DashboardTile.objects.filter(insight=insight)
        .order_by("dashboard_id")
        .values_list("dashboard_id", "dashboard__name")
    ]


def _log_insight_dashboards_change(
    *,
    request: Request,
    insight: Insight,
    dashboards_before: list[dict[str, Any]],
    dashboards_after: list[dict[str, Any]],
) -> None:
    # Same entry as a write of the insight's `dashboards` field, so the insight's history reads the same
    # whichever endpoint placed or removed the tile.
    user = cast(User, request.user)
    log_and_report_insight_activity(
        activity="updated",
        insight=insight,
        insight_id=insight.id,
        insight_short_id=insight.short_id,
        organization_id=insight.team.organization_id,
        team_id=insight.team_id,
        user=user,
        was_impersonated=is_impersonated(request),
        request=request,
        changes=[
            Change(
                type="Insight",
                action="changed",
                field="dashboards",
                before=dashboards_before,
                after=dashboards_after,
            )
        ],
    )


def _report_dashboard_tile_marking_changed(
    *,
    user: User,
    dashboard: Dashboard,
    tile: DashboardTile,
    request: Request | None = None,
) -> None:
    tile_type, widget_type = _tile_type_and_widget_type(tile)
    report_user_action(
        user,
        "dashboard tile marking changed",
        {
            "dashboard_id": dashboard.id,
            "tile_type": tile_type,
            "widget_type": widget_type,
            "badge": tile.badge,
            "has_group_key": tile.group_key is not None,
        },
        team=dashboard.team,
        request=request,
    )


def _report_dashboard_tile_removed(
    *,
    user: User,
    dashboard: Dashboard,
    tile: DashboardTile,
    request: Request | None = None,
) -> None:
    tile_type, widget_type = _tile_type_and_widget_type(tile)
    insight_type = get_insight_type(tile.insight) if tile.insight is not None else None
    properties: dict[str, Any] = {
        "tile_type": tile_type,
        "insight_type": insight_type,
        "dashboard_id": dashboard.id,
    }
    if widget_type is not None:
        properties["widget_type"] = widget_type

    report_user_action(
        user,
        "dashboard tile removed",
        properties,
        team=dashboard.team,
        request=request,
    )

    if widget_type is None:
        return

    widget_properties: dict[str, Any] = {
        "widget_type": widget_type,
        "dashboard_id": dashboard.id,
        "tile_id": tile.id,
    }
    if tile.widget_id is not None:
        widget_properties["widget_id"] = str(tile.widget_id)

    report_user_action(
        user,
        "dashboard widget removed",
        widget_properties,
        team=dashboard.team,
        request=request,
    )


def _report_dashboard_widget_updated(
    *,
    user: User,
    dashboard: Dashboard,
    tile: DashboardTile,
    fields_changed: builtins.list[str],
    request: Request | None = None,
) -> None:
    # Fired only by the dedicated widgets/batch_update endpoint, so it doubles as the signal for
    # whether agents reach for this path rather than the generic dashboard PATCH.
    if tile.widget is None:
        return
    properties: dict[str, Any] = {
        "widget_type": tile.widget.widget_type,
        "dashboard_id": dashboard.id,
        "tile_id": tile.id,
        "fields_changed": fields_changed,
    }
    if tile.widget_id is not None:
        properties["widget_id"] = str(tile.widget_id)

    report_user_action(
        user,
        "dashboard widget updated",
        properties,
        team=dashboard.team,
        request=request,
    )


class DashboardSerializer(DashboardMetadataSerializer):
    tiles = serializers.SerializerMethodField()
    use_template = serializers.CharField(
        write_only=True,
        allow_blank=True,
        required=False,
        help_text="Template key to create the dashboard from a predefined template.",
    )
    use_dashboard = serializers.IntegerField(
        write_only=True,
        allow_null=True,
        required=False,
        help_text="ID of an existing dashboard to duplicate.",
    )
    delete_insights = serializers.BooleanField(
        write_only=True,
        required=False,
        default=False,
        help_text="When deleting, also delete insights that are only on this dashboard.",
    )
    skipped_insights = serializers.SerializerMethodField(
        help_text="IDs of insights this delete or restore left unchanged because you can't edit them. Empty otherwise."
    )
    _create_in_folder = serializers.CharField(required=False, allow_blank=True, write_only=True)

    class Meta:
        model = Dashboard
        fields = [
            *DASHBOARD_SHARED_FIELDS,
            "tiles",
            "use_template",
            "use_dashboard",
            "delete_insights",
            "skipped_insights",
            "_create_in_folder",
        ]
        read_only_fields = [
            "creation_mode",
            "is_shared",
            "user_access_level",
            "last_accessed_at",
        ]

    @extend_schema_field(serializers.ListField(child=serializers.IntegerField()))
    def get_skipped_insights(self, instance: Dashboard) -> list[int]:
        return getattr(self, "_skipped_insight_ids", [])

    def validate_variables(self, value) -> dict:
        if not isinstance(value, dict):
            raise serializers.ValidationError("Variables must be a dictionary")

        return value

    @staticmethod
    def _validated_filters(request_filters: Any) -> dict:
        """Validate and normalize a raw request `filters` payload before it's persisted.

        `filters` is a read-only SerializerMethodField, so DRF's `validate_filters` never runs —
        the write paths read `request.data`/`initial_data` directly. `Dashboard.filters` is opaque
        JSON; this enforces the dict shape and normalizes a `PropertyGroupFilter` dict
        (`{"type": ..., "values": [...]}`) on `properties` to the flat-list contract
        (`DashboardFilter.properties`), so the dict form can't be persisted for readers to trip on."""
        if not isinstance(request_filters, dict):
            raise serializers.ValidationError("Filters must be a dictionary")
        properties = request_filters.get("properties")
        if isinstance(properties, dict) and properties.get("type") not in (None, "AND"):
            raise serializers.ValidationError(
                {"properties": "Property groups must be AND-combined; OR groups are not supported"}
            )
        if properties is not None and not isinstance(properties, (list, dict)):
            raise serializers.ValidationError({"properties": "Must be a list of filters or a property group"})
        try:
            return normalize_dashboard_filters_properties(request_filters)
        except ValueError as error:
            raise serializers.ValidationError({"properties": str(error)}) from error

    @monitor(feature=Feature.DASHBOARD, endpoint="dashboard", method="POST")
    def create(self, validated_data: dict, *args: Any, **kwargs: Any) -> Dashboard:
        request = self.context["request"]
        validated_data["created_by"] = request.user
        team_id = self.context["team_id"]
        team = self.context["get_team"]()
        grid_spacing = validated_data.pop("grid_spacing", None)
        layout_compaction = validated_data.pop("layout_compaction", None)
        group_display = validated_data.pop("group_display", None)
        has_groups = "groups" in validated_data
        groups = validated_data.pop("groups", None)
        has_group_titles = "group_titles" in validated_data
        group_titles = validated_data.pop("group_titles", None)
        current_count = Dashboard.objects.filter(team_id=team_id, deleted=False).count()
        check_count_limit(
            team=team,
            key=LimitKey.MAX_DASHBOARDS_PER_TEAM,
            current_count=current_count,
            user=request.user,
        )
        use_template: str = validated_data.pop("use_template", None)
        use_dashboard: int = validated_data.pop("use_dashboard", None)
        validated_data.pop("delete_insights", None)  # not used during creation
        validated_data = self._update_creation_mode(validated_data, use_template, use_dashboard)
        tags = validated_data.pop("tags", None)  # tags are created separately below as global tag relationships
        existing_dashboard: Dashboard | None = None
        user_access_control = UserAccessControl(user=cast(User, request.user), team=team)
        if use_dashboard:
            try:
                existing_dashboard = Dashboard.objects.get(
                    id=use_dashboard, team__project_id=self.context["get_team"]().project_id
                )
            except Dashboard.DoesNotExist:
                raise serializers.ValidationError({"use_dashboard": "Invalid value provided"})

            # Duplicating a dashboard reads and copies all of its content (filters, variables, tiles, insights),
            # so the caller must have at least viewer access to the source — mirrors the copy_tile/move_tile checks.
            if not user_access_control.check_access_level_for_object(existing_dashboard, "viewer"):
                raise exceptions.PermissionDenied("You don't have permission to view the source dashboard.")

        request_filters = request.data.get("filters")
        if request_filters:
            filters = self._validated_filters(request_filters)
        elif existing_dashboard:
            filters = existing_dashboard.filters
        else:
            filters = {}

        if existing_dashboard and "description" not in validated_data:
            validated_data["description"] = existing_dashboard.description

        if existing_dashboard and existing_dashboard.variables:
            validated_data["variables"] = existing_dashboard.variables

        if existing_dashboard and existing_dashboard.breakdown_colors:
            validated_data["breakdown_colors"] = existing_dashboard.breakdown_colors

        if existing_dashboard and existing_dashboard.data_color_theme_id:
            validated_data["data_color_theme_id"] = existing_dashboard.data_color_theme_id

        if existing_dashboard and existing_dashboard.quick_filter_ids:
            validated_data["quick_filter_ids"] = self._filter_out_non_existing_quick_filter_ids(
                existing_dashboard.quick_filter_ids, team_id
            )

        if existing_dashboard:
            validated_data["customization"] = normalize_dashboard_customization(existing_dashboard.customization)

        if grid_spacing is not None:
            validated_data["customization"] = {
                **validated_data.get("customization", {}),
                "tile_spacing": grid_spacing,
            }
        if layout_compaction is not None:
            validated_data["customization"] = {
                **validated_data.get("customization", {}),
                "layout_compaction": layout_compaction,
            }
        if group_display is not None:
            validated_data["customization"] = {
                **validated_data.get("customization", {}),
                "group_display": group_display,
            }

        def with_requested_groups(customization: dict[str, Any]) -> dict[str, Any]:
            if has_groups:
                customization = _with_groups(customization, groups)
            if has_group_titles:
                customization = _with_group_titles(customization, group_titles)
            return customization

        if (has_groups or has_group_titles) and not use_template:
            validated_data["customization"] = with_requested_groups(validated_data.get("customization", {}))

        with transaction.atomic():
            dashboard = Dashboard.objects.create(team_id=team_id, filters=filters, **validated_data)

            if use_template:
                try:
                    apply_dashboard_template(
                        team_id=team_id,
                        dashboard_id=dashboard.id,
                        template_key=use_template,
                        user_id=cast(User, request.user).id,
                        user_access_control=user_access_control,
                    )
                except (AttributeError, ValueError) as error:
                    logger.error(
                        "dashboard_create.create_from_template_failed",
                        team_id=team_id,
                        template=use_template,
                        error=error,
                        exc_info=True,
                    )
                    raise serializers.ValidationError({"use_template": f"Invalid template provided: {use_template}"})
                # The replica cannot see the row this transaction inserted.
                dashboard.refresh_from_db(using=router.db_for_write(Dashboard))
                # Group settings in the request apply on top of the template's groups, so they wait for the merge.
                if has_groups or has_group_titles:
                    dashboard.customization = with_requested_groups(
                        normalize_dashboard_customization(dashboard.customization)
                    )
                    dashboard.save(update_fields=["customization"])

            elif existing_dashboard:
                existing_tiles = (
                    DashboardTile.objects.filter(dashboard=existing_dashboard)
                    .exclude(deleted=True)
                    .select_related("insight", "text", "button_tile", "widget")
                )
                duplicate_tiles = self.initial_data.get("duplicate_tiles", False)
                for existing_tile in existing_tiles:
                    # Widget tiles move with their widget row; other tiles re-link shared insight/text/button rows.
                    if duplicate_tiles or existing_tile.widget_id is not None:
                        self._deep_duplicate_tiles(dashboard, existing_tile, user_access_control)
                    else:
                        try:
                            existing_tile.copy_to_dashboard(dashboard)
                        except DjangoValidationError:
                            raise serializers.ValidationError("Unable to copy tile due to invalid data.")

            # Manual tag creation since this create method doesn't call super()
            self._attempt_set_tags(tags, dashboard)

        report_user_action(
            request.user,
            "dashboard created",
            {
                **dashboard.get_analytics_metadata(),
                "from_template": bool(use_template),
                "template_key": use_template,
                "duplicated": bool(use_dashboard),
                "duplicated_from_dashboard_id": use_dashboard,
                **self.context.get("creation_event_properties", {}),
            },
            team=dashboard.team,
            request=request,
        )

        return dashboard

    def _deep_duplicate_tiles(
        self, dashboard: Dashboard, existing_tile: DashboardTile, user_access_control: UserAccessControl
    ) -> None:
        DashboardSerializer._check_delivered_dashboard_filters_access(
            cast(User, self.context["request"].user), dashboard, [existing_tile.filters_overrides]
        )
        if existing_tile.insight:
            # Deep duplication serializes and recreates the source insight, so the caller must have viewer
            # access to that specific insight — an insight can be restricted independently of its dashboard.
            if not user_access_control.check_access_level_for_object(existing_tile.insight, "viewer"):
                raise exceptions.PermissionDenied(
                    "You don't have permission to view one of the source dashboard's insights."
                )

            new_data = {
                **InsightSerializer(existing_tile.insight, context=self.context).data,
                "id": None,  # to create a new Insight
                "last_refresh": now(),
                "name": (existing_tile.insight.name + " (Copy)") if existing_tile.insight.name else None,
                # The serialized query applies the request's filter override parameters, which the copy must not keep.
                "query": existing_tile.insight.query,
            }
            new_data.pop("dashboards", None)
            new_tags = new_data.pop("tags", None)
            insight_serializer = InsightSerializer(data=new_data, context=self.context)
            if not insight_serializer.is_valid():
                # `save()` on an invalid serializer is a 500 that names no tile. The copy fails
                # whenever it inherits something invalid, such as a name that " (Copy)" pushes
                # past the column limit, or a definition the insight write rules reject.
                source = existing_tile.insight
                reasons = "; ".join(
                    f"{field}: {' '.join(str(message) for message in messages)}"
                    for field, messages in insight_serializer.errors.items()
                )
                raise exceptions.ValidationError(
                    f'Can\'t copy the insight "{source.name or source.derived_name or source.short_id}". {reasons}'
                )
            insight_serializer.save()
            insight = cast(Insight, insight_serializer.instance)

            # Create new insight's tags separately. Force create tags on dashboard duplication.
            self._attempt_set_tags(new_tags, insight)

            check_can_add_insight_to_dashboard(
                cast(User, self.context["request"].user),
                dashboard,
                insight.query,
                user_access_control,
                tile_overrides=existing_tile.filters_overrides,
            )
            DashboardTile.objects.create(
                dashboard=dashboard,
                team_id=dashboard.team_id,
                insight=insight,
                layouts=existing_tile.layouts,
                color=existing_tile.color,
                filters_overrides=existing_tile.filters_overrides,
                show_description=existing_tile.show_description,
                transparent_background=existing_tile.transparent_background,
                group_key=existing_tile.group_key,
                badge=existing_tile.badge,
            )
        elif existing_tile.text:
            new_data = {
                **TextSerializer(existing_tile.text, context=self.context).data,
                "id": None,  # to create a new Text
            }
            new_data.pop("dashboards", None)
            text_serializer = TextSerializer(data=new_data, context=self.context)
            text_serializer.is_valid()
            text_serializer.save()
            text = cast(Text, text_serializer.instance)
            DashboardTile.objects.create(
                dashboard=dashboard,
                team_id=dashboard.team_id,
                text=text,
                layouts=existing_tile.layouts,
                color=existing_tile.color,
                filters_overrides=existing_tile.filters_overrides,
                show_description=existing_tile.show_description,
                transparent_background=existing_tile.transparent_background,
                group_key=existing_tile.group_key,
                badge=existing_tile.badge,
            )
        elif existing_tile.button_tile:
            new_data = {
                **ButtonTileSerializer(existing_tile.button_tile, context=self.context).data,
                "id": None,
            }
            new_data.pop("dashboards", None)
            button_tile_serializer = ButtonTileSerializer(data=new_data, context=self.context)
            button_tile_serializer.is_valid()
            button_tile_serializer.save()
            button_tile = cast(ButtonTile, button_tile_serializer.instance)
            DashboardTile.objects.create(
                dashboard=dashboard,
                team_id=dashboard.team_id,
                button_tile=button_tile,
                layouts=existing_tile.layouts,
                color=existing_tile.color,
                filters_overrides=existing_tile.filters_overrides,
                show_description=existing_tile.show_description,
                transparent_background=existing_tile.transparent_background,
                group_key=existing_tile.group_key,
                badge=existing_tile.badge,
            )
        elif existing_tile.widget:
            request = self.context["request"]
            DashboardSerializer._clone_widget_tile_to_dashboard(
                existing_tile,
                dashboard,
                cast(User, request.user),
            )

    @staticmethod
    def _clone_widget_tile_to_dashboard(
        source_tile: DashboardTile,
        destination: Dashboard,
        user: User,
        *,
        append_copy_suffix: bool = True,
        keep_group_key: bool = True,
    ) -> DashboardTile:
        if source_tile.widget is None:
            raise serializers.ValidationError("Tile is not a widget tile.")

        DashboardSerializer._check_delivered_dashboard_filters_access(
            user, destination, [source_tile.filters_overrides]
        )
        _check_dashboard_widget_count_limit(dashboard=destination, user=user)

        widget_name = source_tile.widget.name
        duplicate_name: str | None
        if append_copy_suffix and widget_name:
            duplicate_name = f"{widget_name} (Copy)"
        else:
            duplicate_name = widget_name

        widget = DashboardWidget.objects.create(
            team_id=destination.team_id,
            widget_type=source_tile.widget.widget_type,
            name=duplicate_name,
            description=source_tile.widget.description,
            config=source_tile.widget.config,
            created_by=user,
            last_modified_by=user,
        )
        return DashboardTile.objects.create(
            dashboard=destination,
            team_id=destination.team_id,
            widget=widget,
            layouts=source_tile.layouts,
            color=source_tile.color,
            filters_overrides=source_tile.filters_overrides,
            show_description=source_tile.show_description,
            transparent_background=source_tile.transparent_background,
            group_key=source_tile.group_key if keep_group_key else None,
            badge=source_tile.badge,
        )

    @staticmethod
    def _check_widget_tile_product_access(
        widget: DashboardWidget,
        user_access_control: UserAccessControl,
    ) -> None:
        access_error = widget_product_access_error(
            widget_type=widget.widget_type, user_access_control=user_access_control
        )
        if access_error:
            raise exceptions.PermissionDenied(access_error)

    @monitor(feature=Feature.DASHBOARD, endpoint="dashboard", method="PATCH")
    @transaction.atomic
    def update(self, instance: Dashboard, validated_data: dict, *args: Any, **kwargs: Any) -> Dashboard:
        previous_layout_compaction = _effective_layout_compaction(instance.customization)
        previous_group_display = instance.group_display
        # A restore updates a soft-deleted dashboard, which the default manager hides.
        _lock_dashboard_row(instance, include_deleted=True)
        # The whole request is checked once, before any write, so a rejected request changes nothing.
        request_tiles = self.initial_data.get("tiles")
        self._check_delivered_dashboard_filters_access(
            cast(User, self.context["request"].user),
            instance,
            [
                self.initial_data.get("filters"),
                *(
                    tile.get("filters_overrides")
                    for tile in (request_tiles if isinstance(request_tiles, list) else [])
                    if isinstance(tile, dict)
                ),
            ],
        )

        validated_data.pop("use_template", None)  # Remove attribute if present
        grid_spacing = validated_data.pop("grid_spacing", None)
        layout_compaction = validated_data.pop("layout_compaction", None)
        group_display = validated_data.pop("group_display", None)
        if grid_spacing is not None or layout_compaction is not None or group_display is not None:
            validated_data["customization"] = {
                **normalize_dashboard_customization(instance.customization),
                **({"tile_spacing": grid_spacing} if grid_spacing is not None else {}),
                **({"layout_compaction": layout_compaction} if layout_compaction is not None else {}),
                **({"group_display": group_display} if group_display is not None else {}),
            }
        if "groups" in validated_data:
            validated_data["customization"] = _with_groups(
                validated_data.get("customization", normalize_dashboard_customization(instance.customization)),
                validated_data.pop("groups"),
            )
        if "group_titles" in validated_data:
            validated_data["customization"] = _with_group_titles(
                validated_data.get("customization", normalize_dashboard_customization(instance.customization)),
                validated_data.pop("group_titles"),
            )

        being_undeleted = instance.deleted and "deleted" in validated_data and not validated_data["deleted"]
        if being_undeleted:
            self._check_restored_tiles_access(
                instance, cast(User, self.context["request"].user), self.context["view"].user_access_control
            )
            self._undo_delete_related_tiles(instance, self._editable_insight_ids)

        being_deleted = not instance.deleted and validated_data.get("deleted", False)

        initial_data = dict(self.initial_data)

        if validated_data.get("deleted", False):
            delete_insights = self.validated_data.get("delete_insights", False)
            if delete_insights and scopes_caller_lacks(self.context["request"], ["insight:write"]):
                raise InsufficientScope(
                    ["insight:write"], "Deleting a dashboard's insights requires the insight:write scope."
                )
            self._delete_related_tiles(instance, delete_insights)
            from posthog.models.team import Team

            Team.objects.filter(
                primary_dashboard=instance,
                id=instance.team_id,
            ).update(primary_dashboard=None)
            clear_home_tab_dashboard(team_id=instance.team_id, dashboard_id=instance.id)
            group_dashboard_ids = self.context.get("group_type_mapping_dashboard_ids")
            if group_dashboard_ids is None or instance.id in group_dashboard_ids:
                team_id, dashboard_id, project_id = instance.team_id, instance.id, instance.team.project_id
                # The RPC cannot roll back with this transaction, so only clear once the delete commits.
                transaction.on_commit(
                    lambda: clear_dashboard_from_group_type_mapping(
                        team_id=team_id, dashboard_id=dashboard_id, project_id=project_id
                    )
                )

        request_filters = initial_data.get("filters")
        if request_filters is not None:
            instance.filters = self._validated_filters(request_filters)

        request_variables = initial_data.get("variables")
        # An empty dict is a real value here: it clears the last remaining variable override.
        if request_variables is not None:
            if not isinstance(request_variables, dict):
                raise serializers.ValidationError("Variables must be a dictionary")
            instance.variables = request_variables

        self._validate_tiles_before_saving(instance, initial_data.get("tiles", []))

        instance = super().update(instance, validated_data)

        user = cast(User, self.context["request"].user)
        tiles = initial_data.pop("tiles", [])
        # One transaction for the whole loop: a text copy-on-write repoints a tile's text_id,
        # so a later tile failing validation must roll that back too, or a retry with the
        # original text_id can no longer find the tile.
        tile_results: list[tuple[DashboardTile | None, bool]] = []
        tracks_groups = any("group_key" in tile_data for tile_data in tiles)
        group_keys_before = instance.tile_group_keys if tracks_groups else set()
        with transaction.atomic():
            tile_ids = [tile["id"] for tile in tiles if tile.get("id") is not None]
            _lock_insights_of(DashboardTile.objects_including_soft_deleted.filter(dashboard=instance, id__in=tile_ids))
            list(
                DashboardTile.objects_including_soft_deleted.select_for_update(of=("self",))
                .filter(dashboard=instance, id__in=tile_ids)
                .order_by("id")
                .values_list("id", flat=True)
            )
            for tile_data in tiles:
                tile_results.append(self._update_tiles(instance, tile_data, user, request=self.context.get("request")))

        changes_tile_queries = (
            being_undeleted
            or request_filters is not None
            or request_variables is not None
            or any(isinstance(tile, dict) and "filters_overrides" in tile for tile in tiles)
        )
        if changes_tile_queries and not instance.deleted:
            self._check_live_tiles_deliverable(instance, user, self.context["view"].user_access_control)

        # Text and button tiles are always added via PATCH (never during initial dashboard
        # creation), so this update() method is the right place to fire the "tile added"
        # event. The `created` flag from update_or_create ensures we only fire on first
        # insertion, not on subsequent edits to an existing tile.
        for tile, created in tile_results:
            if created and tile is not None and "request" in self.context:
                tile_type, widget_type = DashboardSerializer._tile_added_analytics_fields(tile)
                _report_dashboard_tile_added(
                    user=user,
                    dashboard=instance,
                    tile_type=tile_type,
                    widget_type=widget_type,
                    request=self.context["request"],
                    tile=tile,
                )

        if tracks_groups and "request" in self.context:
            group_keys_after = instance.tile_group_keys
            for _ in group_keys_after - group_keys_before:
                report_user_action(
                    user,
                    "dashboard tile group created",
                    {
                        "dashboard_id": instance.id,
                        "group_display": instance.group_display,
                        "group_count": len(group_keys_after),
                    },
                    team=instance.team,
                    request=self.context["request"],
                )

        duplicate_tiles = initial_data.pop("duplicate_tiles", [])
        if duplicate_tiles:
            user_access_control = UserAccessControl(user=user, team=instance.team)
            for tile_data in duplicate_tiles:
                # nosemgrep: idor-lookup-without-team (scoped via parent viewset get_queryset)
                existing_tile = DashboardTile.objects.get(dashboard=instance, id=tile_data["id"])
                existing_tile.layouts = tile_data.get("layouts", {})
                self._deep_duplicate_tiles(instance, existing_tile, user_access_control)

        if "request" in self.context:
            if layout_compaction is not None and layout_compaction != previous_layout_compaction:
                report_user_action(
                    user,
                    "dashboard grid compaction configured",
                    {
                        "dashboard_id": instance.id,
                        "previous_layout_compaction": previous_layout_compaction,
                        "layout_compaction": layout_compaction,
                    },
                    team=instance.team,
                    request=self.context["request"],
                )
            if group_display is not None and group_display != previous_group_display:
                report_user_action(
                    user,
                    "dashboard group display configured",
                    {
                        "dashboard_id": instance.id,
                        "previous_group_display": previous_group_display,
                        "group_display": group_display,
                    },
                    team=instance.team,
                    request=self.context["request"],
                )
            if being_deleted:
                report_user_action(
                    user,
                    "dashboard deleted",
                    {
                        "dashboard_id": instance.pk,
                        "pinned": instance.pinned,
                        "created_at": instance.created_at,
                        "has_description": instance.description != "",
                        "creation_mode": instance.creation_mode,
                    },
                    team=instance.team,
                    request=self.context["request"],
                )
            else:
                report_user_action(
                    user,
                    "dashboard updated",
                    instance.get_analytics_metadata(),
                    team=instance.team,
                    request=self.context["request"],
                )

        # A rename re-paths the entry in a post-save signal, so the annotation bound before the save now
        # points at the old path. Dropping it sends `filed_entry` back to the file system for the new one.
        instance.__dict__.pop("_folder_id", None)
        instance.__dict__.pop("_folder_path", None)
        return instance

    # Display-only tile fields that may appear in PATCH payloads. Safe to pass to
    # ``update_or_create`` defaults (used by ``_upsert_tile``) and to
    # ``save(update_fields=...)`` (used by ``_update_existing_tile_display_fields``).
    TILE_DISPLAY_FIELDS = {
        "color",
        "layouts",
        "filters_overrides",
        "show_description",
        "transparent_background",
        "group_key",
        "badge",
        "deleted",
    }

    @staticmethod
    def _check_delivered_dashboard_filters_access(user: User, dashboard: Dashboard, filter_sets: list[Any]) -> None:
        """Dashboard filters and tile overrides apply to every tile at render time, on the public
        link and in a subscription delivery, so a filter the editor cannot run must not reach a
        dashboard delivered either way."""
        # Normalized as the save normalizes them, so a filter nested in a property group is checked
        # as the leaf that gets stored.
        try:
            properties = [
                leaf
                for filters in filter_sets
                if isinstance(filters, dict)
                for leaf in dashboard_filter_leaves(DashboardSerializer._validated_filters(filters))
            ]
        except serializers.ValidationError:
            # A stored override can predate save-time validation, so it is read as stored rather than rejected.
            properties = [leaf for filters in filter_sets for leaf in dashboard_filter_leaves(filters)]
        if not properties:
            return
        exposure = DashboardSerializer._delivery_exposure(dashboard)
        if exposure is None:
            return
        if table := table_blocking_property_filters(user, dashboard.team, properties):
            raise serializers.ValidationError(
                f"Can't save these filters: you don't have access to `{table}`, and this dashboard is {exposure}."
            )

    @staticmethod
    def _skips_tile_access_checks(dashboard: Dashboard, user_access_control: UserAccessControl) -> bool:
        if not dashboard.team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL):
            return True
        if user_access_control.is_organization_admin:
            return True
        return False

    @staticmethod
    def _check_live_tiles_deliverable(dashboard: Dashboard, user: User, user_access_control: UserAccessControl) -> None:
        """Dashboard filters, variables and tile overrides run inside each tile's query, and can change
        what it reads, so each live tile is compiled as it now renders. Run after the write, inside its
        transaction, so a rejection rolls the write back."""
        if DashboardSerializer._skips_tile_access_checks(dashboard, user_access_control):
            return
        exposure = DashboardSerializer._delivery_exposure(dashboard)
        if exposure is None:
            return
        if denied_resources := denied_resources_in_dashboard(user, dashboard.team, dashboard):
            denied_names = ", ".join(f"`{name}`" for name in denied_resources)
            raise serializers.ValidationError(
                f"Can't save these filters: you don't have access to {denied_names}, and this dashboard is {exposure}."
            )

    @staticmethod
    def _delivery_exposure(dashboard: Dashboard) -> str | None:
        if is_publicly_shared(dashboard):
            return "publicly shared"
        if dashboard_ids_with_subscriptions([dashboard.id]):
            return "delivered by a subscription"
        return None

    @staticmethod
    def _extract_display_defaults(tile_data: dict, existing_layouts: dict | None = None) -> dict:
        defaults = {k: tile_data[k] for k in DashboardSerializer.TILE_DISPLAY_FIELDS if k in tile_data}
        if "layouts" in defaults:
            layouts_serializer = DashboardPatchTileLayoutsSerializer(data=defaults["layouts"])
            if not layouts_serializer.is_valid():
                raise serializers.ValidationError({"layouts": layouts_serializer.errors})
            defaults["layouts"] = {**(existing_layouts or {}), **layouts_serializer.validated_data}
            if layouts_serializer.validated_data and "sm" not in defaults["layouts"]:
                raise serializers.ValidationError({"layouts": {"sm": ["This field is required."]}})
        # `filters_overrides` is opaque JSON with the same `properties` shape ambiguity as dashboard
        # `filters` — normalize a PropertyGroupFilter dict on `properties` to the flat-list contract so
        # a malformed tile override can't be persisted for the merge/contradiction code to trip on.
        if "filters_overrides" in defaults:
            tile_filters = defaults["filters_overrides"]
            if tile_filters is not None:
                defaults["filters_overrides"] = DashboardSerializer._validated_filters(tile_filters)
        defaults.update(DashboardSerializer._validated_tile_marking(defaults))
        return defaults

    @staticmethod
    def _validated_tile_marking(tile_fields: dict) -> dict:
        marking: dict = {}
        if "group_key" in tile_fields:
            with _customization_rejected_as_400():
                marking["group_key"] = validated_group_key(tile_fields["group_key"])
        if "badge" in tile_fields:
            if tile_fields["badge"] not in (None, *DashboardTileBadge.values):
                raise serializers.ValidationError(
                    {"badge": f"Badge must be one of {', '.join(DashboardTileBadge.values)}, or null to remove it."}
                )
            marking["badge"] = tile_fields["badge"]
        return marking

    @staticmethod
    def _validate_tiles_before_saving(instance: Dashboard, tiles: list[dict]) -> None:
        for tile in tiles:
            DashboardSerializer._validated_tile_marking(tile)

        display_only_tiles = [
            tile
            for tile in tiles
            if tile.get("id") is not None
            and not tile.get("text")
            and not tile.get("button_tile")
            and not tile.get("widget")
            and any(field in tile for field in DashboardSerializer.TILE_DISPLAY_FIELDS)
        ]
        tile_ids = {tile["id"] for tile in display_only_tiles}
        if not tile_ids:
            return

        found_tile_ids = set(
            DashboardTile.objects_including_soft_deleted.filter(id__in=tile_ids, dashboard=instance).values_list(
                "id", flat=True
            )
        )
        missing_tile_ids = sorted(tile_ids - found_tile_ids)
        if missing_tile_ids:
            raise serializers.ValidationError({"tiles": f"Tile IDs not found on this dashboard: {missing_tile_ids}."})

    @staticmethod
    def _widget_tile_validation_error(exc: serializers.ValidationError) -> serializers.ValidationError:
        detail = exc.detail
        if isinstance(detail, dict) and "widget" in detail and len(detail) == 1:
            return exc
        if isinstance(detail, dict):
            if "widget_type" in detail:
                return serializers.ValidationError({"widget": detail["widget_type"]})
            if "config" in detail:
                return serializers.ValidationError({"widget": detail["config"]})
        return serializers.ValidationError({"widget": detail})

    @staticmethod
    def _validated_patch_widget_payload(widget_json: dict[str, Any]) -> dict[str, Any]:
        allowed_keys = ("id", "widget_type", "config", "name", "description")
        payload = {key: widget_json[key] for key in allowed_keys if key in widget_json}
        serializer = DashboardPatchWidgetSerializer(data=payload)
        if not serializer.is_valid():
            raise serializers.ValidationError({"widget": serializer.errors})
        return cast(dict[str, Any], serializer.validated_data)

    @staticmethod
    def _apply_patch_widget_update(
        *,
        widget_id: uuid.UUID,
        widget_data: dict[str, Any],
        user: User,
        user_access_control: UserAccessControl,
        dashboard: Dashboard,
        request: Request | None = None,
    ) -> None:
        patch_fields = ("widget_type", "config", "name", "description")
        patch_widget_type = widget_data.get("widget_type")
        updated = update_widget(
            team_id=dashboard.team_id,
            widget_id=widget_id,
            user=user,
            user_access_control=user_access_control,
            patch=WidgetPatch(
                fields_set=frozenset(field for field in patch_fields if field in widget_data),
                widget_type=str(patch_widget_type) if patch_widget_type is not None else None,
                config=widget_data.get("config"),
                name=widget_data.get("name"),
                description=widget_data.get("description", ""),
            ),
        )
        if updated.filters_changed:
            report_user_action(
                user,
                "dashboard widget filters updated",
                {
                    "widget_type": updated.widget_type,
                    "dashboard_id": dashboard.id,
                    "widget_id": str(widget_id),
                    "filters_count": updated.filters_count,
                },
                team=dashboard.team,
                request=request,
            )

    @staticmethod
    def _upsert_tile(instance: Dashboard, tile_data: dict, **extra_defaults: Any) -> tuple[DashboardTile, bool]:
        tile_defaults = DashboardSerializer._extract_display_defaults(tile_data)
        # nosemgrep: idor-lookup-without-team -- dashboard=instance constrains to team
        return DashboardTile.objects_including_soft_deleted.update_or_create(
            id=tile_data.get("id", None),  # type: ignore[misc]  # id=None matches no row, so a new tile is created
            dashboard=instance,
            defaults={**tile_defaults, **extra_defaults, "dashboard": instance},
        )

    @staticmethod
    def _update_existing_tile_display_fields(
        instance: Dashboard, tile_data: dict, user: User, request: Request | None = None
    ) -> tuple[DashboardTile | None, bool]:
        """Update display fields on an existing tile.

        A display-only payload carries no insight/text/button_tile FK, so it cannot satisfy
        the ``dash_tile_exactly_one_related_object`` CHECK constraint if it falls through to
        an INSERT. Never INSERT here.

        Returns the updated tile and whether this payload transitioned it to soft-deleted.
        """
        tile_id = tile_data.get("id")
        if tile_id is None:
            return None, False

        existing = (
            DashboardTile.objects_including_soft_deleted.filter(
                id=tile_id, dashboard=instance, dashboard__team_id=instance.team_id
            )
            .select_related("widget")
            .first()
        )
        if existing is None:
            raise serializers.ValidationError({"tiles": f"Tile ID {tile_id} is not on this dashboard."})

        tile_defaults = DashboardSerializer._extract_display_defaults(tile_data, existing.layouts)
        if not tile_defaults:
            return None, False

        became_deleted = bool(tile_defaults.get("deleted")) and not existing.deleted
        # `deleted` is raw request input; coerce it exactly as the ORM will on save, so a value
        # Django stores as False but Python reads as truthy ("0", "False") can't skip the gate.
        deleted_field = DashboardTile._meta.get_field("deleted")
        became_live = (
            existing.deleted and "deleted" in tile_defaults and not deleted_field.to_python(tile_defaults["deleted"])
        )

        # Un-deleting a tile re-exposes its insight on the dashboard's public link.
        insight = existing.insight
        if became_live and insight is not None:
            # The public link would show an insight the editor can't open themselves.
            if not _can_view_insight(insight):
                raise exceptions.PermissionDenied("You don't have permission to view this tile's insight.")
            _lock_insight_query(insight)
            check_can_add_insight_to_dashboard(
                user,
                instance,
                insight.query,
                tile_overrides=tile_data.get("filters_overrides", existing.filters_overrides),
            )
        # The stored overrides come back with the tile, and they were not checked while it was hidden.
        if became_live and "filters_overrides" not in tile_data:
            DashboardSerializer._check_delivered_dashboard_filters_access(user, instance, [existing.filters_overrides])

        marking_changed = any(
            getattr(existing, field) != tile_defaults[field]
            for field in ("group_key", "badge")
            if field in tile_defaults
        )

        for attr, val in tile_defaults.items():
            setattr(existing, attr, val)
        # update_fields scopes the UPDATE to only the columns we changed, so concurrent writes
        # to other columns aren't clobbered by our stale read. save() (vs queryset.update())
        # keeps DashboardTile.save() side effects like filters_hash upkeep.
        existing.save(update_fields=list(tile_defaults.keys()))
        if marking_changed:
            _report_dashboard_tile_marking_changed(user=user, dashboard=instance, tile=existing, request=request)
        return existing, became_deleted

    @staticmethod
    def _tile_added_analytics_fields(tile: DashboardTile) -> tuple[str, str | None]:
        return _tile_type_and_widget_type(tile)

    @staticmethod
    def _update_tiles(
        instance: Dashboard, tile_data: dict, user: User, request: Request | None = None
    ) -> tuple[DashboardTile | None, bool]:
        """Returns the upserted tile and whether it was newly created, or (None, False) for display-only updates."""
        tile_data.pop("is_cached", None)  # read only field
        tile_data.pop("order", None)  # read only field

        if tile_data.get("text", None):
            text_json: dict = tile_data.get("text", {})
            created_by_json = text_json.get("created_by", None)
            if created_by_json:
                last_modified_by = user
                try:
                    created_by = User.objects.get(
                        id=created_by_json.get("id"),
                        organization_membership__organization_id=instance.team.organization_id,
                    )
                except User.DoesNotExist:
                    raise serializers.ValidationError("User not found in this organization.")
            else:
                created_by = user
                last_modified_by = None

            text_data = {**tile_data["text"], "team": instance.team_id}
            text_serializer = TextSerializer(data=text_data)
            if not text_serializer.is_valid():
                raise serializers.ValidationError({"text": text_serializer.errors})

            validated_data = text_serializer.validated_data
            validated_data["created_by"] = created_by
            validated_data["last_modified_by"] = last_modified_by
            validated_data["last_modified_at"] = now()

            with transaction.atomic():
                existing_text_id = text_json.get("id", None)
                if existing_text_id:
                    tile_id = tile_data.get("id")
                    if tile_id is None:
                        raise serializers.ValidationError({"text": "Text tile not found."})
                    try:
                        existing_tile = DashboardTile.objects.select_related("text").get(
                            id=tile_id,
                            dashboard=instance,
                            text_id=existing_text_id,
                        )
                        text = _copy_text_if_shared(existing_tile)
                        for attr, val in validated_data.items():
                            setattr(text, attr, val)
                        text.save()
                    except DashboardTile.DoesNotExist:
                        raise serializers.ValidationError({"text": "Text tile not found."})
                else:
                    text = Text.objects.create(**validated_data)
                tile, created = DashboardSerializer._upsert_tile(instance, tile_data, text=text)
            return tile, created
        elif tile_data.get("button_tile", None):
            button_tile_json: dict = tile_data.get("button_tile", {})
            created_by_json = button_tile_json.get("created_by", None)
            if created_by_json:
                last_modified_by = user
                try:
                    created_by = User.objects.get(
                        id=created_by_json.get("id"),
                        organization_membership__organization_id=instance.team.organization_id,
                    )
                except User.DoesNotExist:
                    raise serializers.ValidationError("User not found in this organization.")
            else:
                created_by = user
                last_modified_by = None

            button_tile_data = {**tile_data["button_tile"], "team": instance.team_id}
            button_tile_serializer = ButtonTileSerializer(data=button_tile_data)
            if not button_tile_serializer.is_valid():
                raise serializers.ValidationError({"button_tile": button_tile_serializer.errors})

            validated_data = button_tile_serializer.validated_data
            validated_data["created_by"] = created_by
            validated_data["last_modified_by"] = last_modified_by
            validated_data["last_modified_at"] = now()

            with transaction.atomic():
                existing_button_id = button_tile_json.get("id", None)
                if existing_button_id:
                    tile_id = tile_data.get("id")
                    if tile_id is None:
                        raise serializers.ValidationError({"button_tile": "Button tile not found."})
                    try:
                        existing_tile = DashboardTile.objects.get(
                            id=tile_id,
                            dashboard=instance,
                            button_tile_id=existing_button_id,
                        )
                        button_tile = _copy_button_if_shared(existing_tile)
                        for attr, val in validated_data.items():
                            setattr(button_tile, attr, val)
                        button_tile.save()
                    except DashboardTile.DoesNotExist:
                        raise serializers.ValidationError({"button_tile": "Button tile not found."})
                else:
                    button_tile = ButtonTile.objects.create(**validated_data)
                tile, created = DashboardSerializer._upsert_tile(instance, tile_data, button_tile=button_tile)
            return tile, created
        elif tile_data.get("widget", None):
            widget_json: dict = tile_data.get("widget", {})
            widget_data = DashboardSerializer._validated_patch_widget_payload(widget_json)

            user_access_control = UserAccessControl(user=user, team=instance.team)
            existing_widget_id = widget_data.get("id")

            if existing_widget_id:
                try:
                    widget = DashboardWidget.objects.get(id=existing_widget_id, team_id=instance.team_id)
                    if not DashboardTile.objects.filter(dashboard=instance, widget_id=existing_widget_id).exists():
                        raise serializers.ValidationError({"widget": "Widget tile not found."})
                    DashboardSerializer._apply_patch_widget_update(
                        widget_id=widget.id,
                        widget_data=widget_data,
                        user=user,
                        user_access_control=user_access_control,
                        dashboard=instance,
                        request=request,
                    )
                except DashboardWidget.DoesNotExist:
                    raise serializers.ValidationError({"widget": "Widget not found in this team."})
            else:
                try:
                    new_widget = validate_new_widget(
                        team=instance.team,
                        user=user,
                        user_access_control=user_access_control,
                        widget_type=str(widget_data["widget_type"]),
                        config=widget_data.get("config", {}),
                    )
                except serializers.ValidationError as exc:
                    raise DashboardSerializer._widget_tile_validation_error(exc) from exc

                _check_dashboard_widget_count_limit(dashboard=instance, user=user)

                widget = DashboardWidget.objects.create(
                    team_id=instance.team_id,
                    widget_type=new_widget.widget_type,
                    name=widget_data.get("name") or None,
                    description=widget_data.get("description", ""),
                    config=new_widget.config,
                    created_by=user,
                    last_modified_by=user,
                )
            tile, created = DashboardSerializer._upsert_tile(instance, tile_data, widget=widget)
            return tile, created
        elif (
            "deleted" in tile_data
            or "color" in tile_data
            or "layouts" in tile_data
            or "filters_overrides" in tile_data
            or "show_description" in tile_data
            or "transparent_background" in tile_data
            or "group_key" in tile_data
            or "badge" in tile_data
        ):
            tile_data.pop("insight", None)  # don't ever update insight tiles here
            updated_tile, became_deleted = DashboardSerializer._update_existing_tile_display_fields(
                instance, tile_data, user, request
            )
            # The dashboard UI soft-deletes tiles through this PATCH path rather than the
            # delete_tile endpoint, so removal analytics must fire here too.
            if became_deleted and updated_tile is not None:
                _report_dashboard_tile_removed(
                    user=user,
                    dashboard=instance,
                    tile=updated_tile,
                    request=request,
                )

        return None, False

    def _editable_insight_ids(self, insights: list[tuple[int, int, int | None]]) -> list[int]:
        """The cascade writes each insight's `deleted` flag, so it needs what the insight endpoint needs:
        `insight:write` on the token and editor access on each insight. Takes (id, team_id, created_by_id)."""
        if scopes_caller_lacks(self.context["request"], ["insight:write"]):
            denied = {str(id) for id, _, _ in insights}
        else:
            allowed = authorization.check(
                [
                    CheckRequest(
                        resource=Resource(
                            type=ResourceType.INSIGHT, id=str(id), project_id=team_id, created_by_id=created_by_id
                        ),
                        action=Action.EDIT,
                    )
                    for id, team_id, created_by_id in insights
                ]
            )
            denied = {str(id) for (id, _, _), ok in zip(insights, allowed) if not ok}
        self._skipped_insight_ids = sorted(int(id) for id in denied)
        return [id for id, _, _ in insights if str(id) not in denied]

    def _delete_related_tiles(self, instance: Dashboard, delete_related_insights: bool) -> None:
        if delete_related_insights:
            # Count only non-deleted tiles. Note: deleted is nullable, so we exclude deleted=True
            # rather than filtering for deleted=False (which would miss deleted=None)
            insight_ids_to_delete = self._editable_insight_ids(
                list(
                    instance.tiles.filter(insight__isnull=False)
                    .annotate(
                        insight_tile_count=Count(
                            "insight__dashboard_tiles",
                            filter=~Q(insight__dashboard_tiles__deleted=True),
                        )
                    )
                    .filter(insight_tile_count=1)
                    .values_list("insight_id", "insight__team_id", "insight__created_by_id")
                )
            )

            if insight_ids_to_delete:
                # nosemgrep: idor-lookup-without-team
                Insight.objects.filter(id__in=insight_ids_to_delete).update(deleted=True)
                # Bulk update bypasses signals, so the FileSystemSyncMixin can't prune the
                # corresponding FileSystem rows. Without this, stale entries linger in the
                # Recents sidebar and clicking them lands on an "Insight not found" page.
                DashboardSerializer._sync_filesystem_for_insights(insight_ids_to_delete, instance.team_id)

        DashboardTile.objects_including_soft_deleted.filter(dashboard__id=instance.id).update(deleted=True)

    @staticmethod
    def _check_restored_tiles_access(instance: Dashboard, user: User, user_access_control: UserAccessControl) -> None:
        """A dashboard restore brings every tile back without a tile write, so the check that
        gates a single tile restore runs here, once over every insight the restore shows again.
        An insight can be edited while its dashboard is deleted, so its query may have changed
        since. The exposure is decided once and the queries compile against one schema, so a
        restore costs one check rather than one per tile."""
        if DashboardSerializer._skips_tile_access_checks(instance, user_access_control):
            return
        exposure = dashboard_shared_or_subscribed(instance)
        if exposure is None:
            return
        _lock_insights_of(DashboardTile.objects_including_soft_deleted.filter(dashboard_id=instance.id, deleted=True))
        restored_insights = (
            Insight.objects_including_soft_deleted.filter(
                dashboard_tiles__dashboard_id=instance.id, dashboard_tiles__deleted=True
            )
            .distinct()
            .values_list("pk", "team_id", "created_by_id")
        )
        if not all(
            authorization.check(
                resource=Resource(
                    type=ResourceType.INSIGHT, id=str(pk), project_id=team_id, created_by_id=created_by_id
                ),
                action=Action.VIEW,
            )
            for pk, team_id, created_by_id in restored_insights
        ):
            raise exceptions.PermissionDenied("You don't have permission to view one of this dashboard's insights.")
        restored_tiles = list(
            DashboardTile.objects_including_soft_deleted.filter(
                dashboard_id=instance.id, deleted=True, insight__isnull=False
            ).values_list("insight__query", "filters_overrides")
        )
        queries = [
            tile_query
            for query, tile_overrides in restored_tiles
            if isinstance(query, dict)
            for tile_query in dashboard_tile_queries(
                instance.team, query, instance.filters, tile_overrides, instance.variables
            )
        ]
        denied_resources = denied_query_resources_where_run(user, instance.team, instance, queries)
        overrides = DashboardTile.objects_including_soft_deleted.filter(
            dashboard_id=instance.id, deleted=True
        ).values_list("filters_overrides", flat=True)
        leaves = [leaf for override in overrides for leaf in dashboard_filter_leaves(override)]
        if table := table_blocking_property_filters(user, instance.team, leaves):
            denied_resources = sorted({*denied_resources, table})
        if denied_resources:
            denied_names = ", ".join(f"`{name}`" for name in denied_resources)
            raise serializers.ValidationError(
                f"Can't restore this dashboard: you don't have access to {denied_names}, and this dashboard is {exposure}."
            )

    @staticmethod
    def _undo_delete_related_tiles(
        instance: Dashboard,
        editable_insight_ids: Callable[[list[tuple[int, int, int | None]]], list[int]] | None = None,
    ) -> None:
        # The default Insight manager excludes deleted=True, so traversing tile.insight returns None
        # for soft-deleted rows. Query the unfiltered manager directly to find the insights that
        # need to be restored alongside the dashboard.
        insights_to_undelete = list(
            Insight.objects_including_soft_deleted.filter(
                dashboard_tiles__dashboard_id=instance.id, deleted=True
            ).distinct()
        )
        if editable_insight_ids is not None:
            editable = set(
                editable_insight_ids(
                    [(insight.id, insight.team_id, insight.created_by_id) for insight in insights_to_undelete]
                )
            )
            insights_to_undelete = [insight for insight in insights_to_undelete if insight.id in editable]
        restored_ids = {insight.id for insight in insights_to_undelete}
        # A tile whose insight stays deleted stays hidden, so it can't come back later without the tile checks.
        still_deleted = {
            insight_id
            for insight_id in Insight.objects_including_soft_deleted.filter(
                dashboard_tiles__dashboard_id=instance.id, deleted=True
            ).values_list("id", flat=True)
            if insight_id not in restored_ids
        }
        DashboardTile.objects_including_soft_deleted.filter(dashboard__id=instance.id).exclude(
            insight_id__in=still_deleted
        ).update(deleted=False)
        for insight in insights_to_undelete:
            insight.deleted = False
        if insights_to_undelete:
            Insight.objects_including_soft_deleted.bulk_update(insights_to_undelete, ["deleted"])
            # bulk_update also bypasses signals — re-sync FileSystem so restored insights reappear.
            DashboardSerializer._sync_filesystem_for_insights(
                [insight.id for insight in insights_to_undelete], instance.team_id
            )

    @staticmethod
    def _sync_filesystem_for_insights(insight_ids: list[int], team_id: int) -> None:
        """Re-run FileSystem sync for insights whose ``deleted`` flag was changed via bulk update."""
        # The default Insight manager excludes deleted=True, so use the unfiltered manager —
        # this helper is invoked specifically after bulk deletes/undeletes and must see both.
        insights = Insight.objects_including_soft_deleted.filter(id__in=insight_ids, team_id=team_id).select_related(
            "team"
        )
        for insight in insights:
            fs_data = insight.get_file_system_representation()
            try:
                if fs_data.should_delete:
                    delete_file(team=insight.team, file_type=fs_data.type, ref=fs_data.ref, surface=fs_data.surface)
                else:
                    create_or_update_file(
                        team=insight.team,
                        base_folder=fs_data.base_folder,
                        name=fs_data.name,
                        file_type=fs_data.type,
                        ref=fs_data.ref,
                        href=fs_data.href,
                        meta=fs_data.meta,
                        created_at=fs_data.meta.get("created_at") or insight.created_at,
                        created_by_id=fs_data.meta.get("created_by") or insight.created_by_id,
                        surface=fs_data.surface,
                    )
            except Exception as exc:
                # Mirror the signal-handler stance: never raise from sync, but surface it.
                capture_exception(exc, additional_properties={"insight_id": insight.id, "team_id": team_id})

    @tracer.start_as_current_span("DashboardSerializer.get_tiles")
    def get_tiles(self, dashboard: Dashboard) -> Optional[list[ReturnDict]]:
        if self.context["view"].action == "list":
            return None

        # used by insight serializer to load insight filters in correct context
        self.context.update({"dashboard": dashboard})

        serialized_tiles: list[ReturnDict] = []

        tiles = DashboardTile.dashboard_queryset(dashboard.tiles.all()).prefetch_related(*tile_insight_prefetches())

        team = self.context["get_team"]()
        chained_tile_refresh_enabled = posthoganalytics.feature_enabled(
            "chained_dashboard_tile_refresh",
            str(team.organization_id),
            groups={"organization": str(team.organization_id)},
            group_properties={"organization": {"id": str(team.organization_id)}},
        )

        layout_size = "sm"  # default layout size

        # Sort tiles by layout to ensure insights are computed in order of appearance on dashboard
        # Use the specified layout size to get the correct order for the current viewport
        sorted_tiles = DashboardTile.sort_tiles_by_layout(tiles, layout_size)

        request_user = getattr(self.context.get("request"), "user", None)
        with (
            task_chain_context() if chained_tile_refresh_enabled else nullcontext(),
            shared_tile_work(
                team,
                request_user if isinstance(request_user, User) else None,
                # Tiles served without results build no cache keys, so their names would be looked up for nothing.
                ()
                if self.context.get("omit_insight_results")
                else (
                    sql for tile in sorted_tiles if tile.insight is not None and (sql := _hogql_of(tile.insight.query))
                ),
            ),
        ):
            # Handle case where there are no tiles
            if not sorted_tiles:
                return []

            # One serializer reused across tiles: constructing DashboardTileSerializer per tile
            # deep-copies every declared field of the tile + nested insight serializers, which
            # dominates CPU on large dashboards. Per-tile state is passed via the shared context.
            # (dashboard, insight) is unique per dashboard, so the per-instance insight_result
            # cache never leaks a result from one tile to another.
            tile_context = {**self.context, **tile_insights_context(sorted_tiles)}
            reused_serializer = DashboardTileSerializer(context=tile_context)
            for order, tile in enumerate(sorted_tiles):
                tile_context.update({"dashboard_tile": tile, "order": order})

                if isinstance(tile.layouts, str):
                    tile.layouts = json.loads(tile.layouts)

                try:
                    tile_data = reused_serializer.to_representation(tile)
                except Exception:
                    order, tile_data = serialize_tile_with_context(tile, order, self.context)
                serialized_tiles.append(cast(ReturnDict, tile_data))

        return serialized_tiles

    def validate(self, data):
        if data.get("use_dashboard", None) and data.get("use_template", None):
            raise serializers.ValidationError("`use_dashboard` and `use_template` cannot be used together")
        return super().validate(data)

    def _update_creation_mode(self, validated_data, use_template: str, use_dashboard: int):
        if use_template:
            return {**validated_data, "creation_mode": "template"}
        if use_dashboard:
            return {**validated_data, "creation_mode": "duplicate"}

        return {**validated_data, "creation_mode": "default"}


class DashboardSubscribeNudgeResponseSerializer(serializers.Serializer):
    created = serializers.BooleanField(
        help_text="Whether a nudge notification was created. False when one was already sent recently "
        "for this user and dashboard, or when in-app notifications are unavailable."
    )


ACTIVITY_SUMMARY_RECENT_VIEW_DAYS = 30


class DashboardActivitySummarySerializer(serializers.Serializer):
    last_edited_at = serializers.DateTimeField(
        allow_null=True, help_text="When the dashboard was last changed, from its activity log. Null if never logged."
    )
    last_edited_by = UserBasicSerializer(allow_null=True, help_text="Who made the last logged change.")
    last_edited_client = serializers.CharField(
        allow_null=True, help_text="Client that made the last logged change, e.g. 'mcp'. Null for the web app."
    )
    last_viewed_by_others_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When someone other than the requesting user last opened the dashboard in the app. "
        "Programmatic reads (API, MCP, subscriptions) do not count.",
    )
    last_viewed_by_others_user = UserBasicSerializer(allow_null=True, help_text="Who that last viewer was.")
    recent_viewer_count = serializers.IntegerField(
        help_text=f"Number of people, including the requesting user, who opened the dashboard in the app "
        f"in the last {ACTIVITY_SUMMARY_RECENT_VIEW_DAYS} days."
    )


def _parse_tags_filter(values: list[str]) -> list[str]:
    # Other list endpoints take `?tags=["a","b"]`, so accept that here too. Repeated `?tags=a&tags=b`
    # and a bare `?tags=a` stay supported for existing callers.
    tags: list[str] = []
    for value in values:
        if value.lstrip().startswith("["):
            try:
                decoded = json.loads(value)
            except (ValueError, RecursionError):
                decoded = None
            if isinstance(decoded, list):
                tags.extend(tag for tag in decoded if isinstance(tag, str))
                continue
        tags.append(value)
    return tags


def _sql_tile_bucket(data: Any) -> str:
    """Bucket the board's SQL-backed tile count so it can label a metric without unbounded cardinality."""

    def as_dict(value: Any) -> dict:
        # Error-fallback tiles keep whatever malformed query was saved, so any level may be a non-dict.
        return value if isinstance(value, dict) else {}

    count = 0
    tiles = as_dict(data).get("tiles")
    for tile in tiles if isinstance(tiles, list) else []:
        query = as_dict(as_dict(as_dict(tile).get("insight")).get("query"))
        if query.get("kind") == "HogQLQuery" or as_dict(query.get("source")).get("kind") == "HogQLQuery":
            count += 1
    if count == 0:
        return "0"
    if count <= 20:
        return "1-20"
    return "21-50" if count <= 50 else ">50"


def _record_dashboard_view(dashboard: Dashboard, access_method: DashboardAccessMethod) -> None:
    # The facade stamps its own copy of the row, so copy the stamp onto this instance before it is serialized.
    last_accessed_at = record_dashboard_view(dashboard_id=dashboard.id, access_method=access_method)
    if last_accessed_at is not None:
        dashboard.last_accessed_at = last_accessed_at


def _can_view_insight(insight: Insight) -> bool:
    # Source and destination can sit in sibling environments, so the rules are read from the insight's own team.
    resource = Resource(
        type=ResourceType.INSIGHT,
        id=str(insight.pk),
        project_id=insight.team_id,
        created_by_id=insight.created_by_id,
    )
    return authorization.check(resource=resource, action=Action.VIEW)


def _check_tile_deliverable(
    user: User, destination: Dashboard, tile: DashboardTile, user_access_control: UserAccessControl | None
) -> None:
    """Raise if the tile, once live on `destination`, would deliver a filter or query the editor can't run."""
    DashboardSerializer._check_delivered_dashboard_filters_access(user, destination, [tile.filters_overrides])
    if tile.insight is not None:
        _lock_insight_query(tile.insight)
        check_can_add_insight_to_dashboard(
            user, destination, tile.insight.query, user_access_control, tile_overrides=tile.filters_overrides
        )


def _lock_insight_query(insight: Insight) -> None:
    # An insight save takes this lock before it checks its query, so the query checked after
    # this call is the query the tile shows once the transfer commits.
    try:
        insight.query = locked_insight_query(team_id=insight.team_id, insight_id=insight.id)
    except LookupError:
        raise exceptions.NotFound()


def _lock_insights_of(tiles: QuerySet[DashboardTile]) -> None:
    # An insight delete locks the insight before it updates its tiles. Taking the insight locks
    # before the tile locks, in id order, keeps one lock order across requests, so they cannot deadlock.
    insights = tiles.filter(insight_id__isnull=False).values_list("insight_id", "insight__team_id")
    for insight_id, team_id in sorted(set(insights)):
        lock_insight_for_evaluation(team_id=team_id, insight_id=insight_id)


def _lock_dashboard_row(dashboard: Dashboard, *, include_deleted: bool = False) -> None:
    # Enabling sharing locks this row too, so the share state checked under this lock can't change before commit.
    manager = Dashboard.objects_including_soft_deleted if include_deleted else Dashboard.objects
    if not manager.select_for_update(no_key=True).filter(pk=dashboard.pk).exists():
        raise exceptions.NotFound()
    # The caller loaded the dashboard before the lock. A tile check compiles each tile with these
    # filters, and saving a stale copy would write back filters another request changed meanwhile.
    dashboard.refresh_from_db(fields=["filters", "variables"])


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                "tags",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    'Optional. Return only dashboards with at least one of these tags, as a JSON array, e.g. `["a","b"]`.'
                ),
            ),
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Optional. Match against dashboard `name`, `description`, and tag names. Returns exact "
                    "(case-insensitive substring) matches only; if no exact match exists, returns similar "
                    "(fuzzy trigram — typos, transpositions, prefix-as-you-type) matches instead. Results "
                    "are then ordered by relevance, then pinned status, then name; each result's `search_match_type` is "
                    "`exact` or `similar`. When omitted, dashboards are ordered by pinned status then "
                    "alphabetical name. Capped at 200 characters; longer queries return a 400 error."
                ),
            ),
            OpenApiParameter(
                "folder",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Optional. Return only dashboards filed directly in this project-tree folder, e.g. "
                    "'Unfiled/Dashboards'. An empty string matches dashboards at the project root. Nested "
                    "sub-folders are not included."
                ),
            ),
            OpenApiParameter(
                "pinned",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Optional. Return only pinned dashboards.",
            ),
            OpenApiParameter(
                "exclude_generated",
                OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Optional. Exclude dashboards that PostHog generated.",
            ),
            OpenApiParameter(
                "created_by",
                OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Optional. Return only dashboards created by the user with this UUID.",
            ),
            OpenApiParameter(
                "ordering",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                enum=["-last_viewed_at"],
                description=(
                    "Optional. `-last_viewed_at` puts the dashboards you viewed most recently first. A dashboard "
                    "you never viewed sorts by its creation time. This order replaces the search relevance order."
                ),
            ),
        ],
    ),
    # Dashboards nest insight payloads via `tiles[].insight`, so the deprecated-`dashboards`-field
    # opt-in applies here too — on every action whose response uses DashboardSerializer.
    create=extend_schema(parameters=[INCLUDE_DASHBOARDS_PARAMETER]),
    retrieve=extend_schema(parameters=[INCLUDE_DASHBOARDS_PARAMETER]),
    update=extend_schema(parameters=[INCLUDE_DASHBOARDS_PARAMETER]),
    partial_update=extend_schema(request=PatchedDashboardOpenApiSerializer, parameters=[INCLUDE_DASHBOARDS_PARAMETER]),
)
class DashboardsViewSet(
    TeamAndOrgViewSetMixin,
    AccessControlViewSetMixin,
    TaggedItemViewSetMixin,
    ForbidDestroyModel,
    viewsets.ModelViewSet,
):
    scope_object = "dashboard"
    # Record a tags change per dashboard when bulk_update_tags mutates it, matching the single-object path.
    bulk_tag_activity_scope = "Dashboard"
    queryset = Dashboard.objects_including_soft_deleted.order_by("-pinned", "name", "id")
    permission_classes = [CanEditDashboard]
    renderer_classes = [SafeJSONRenderer, ServerSentEventRenderer]

    TEMPLATE_MAP = {
        "llm-analytics": ai_observability_api.default_dashboard_template,
        "mcp-analytics": mcp_analytics_api.default_dashboard_template,
    }

    @validated_request(
        request_serializer=DashboardBulkDeleteRequestSerializer,
        responses={200: DashboardBulkDeleteResponseSerializer},
        description="Soft-delete up to 100 dashboards. Optionally delete insights with no remaining dashboard. Report missing or inaccessible dashboards as skipped.",
    )
    @action(methods=["POST"], detail=False, required_scopes=["dashboard:write"], renderer_classes=[SafeJSONRenderer])
    def bulk_delete(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        ids: list[int] = list(dict.fromkeys(request.validated_data["ids"]))
        dashboards = {dashboard.id: dashboard for dashboard in self.get_queryset().filter(id__in=ids)}
        deleted: list[int] = []
        skipped: list[dict[str, int | str]] = []
        skipped_insights: list[int] = []
        serializer_context = self.get_serializer_context()
        serializer_context["group_type_mapping_dashboard_ids"] = get_group_type_mapping_dashboard_ids(
            self.team.project_id
        )
        for dashboard_id in ids:
            dashboard = dashboards.get(dashboard_id)
            if dashboard is None:
                skipped.append({"id": dashboard_id, "reason": "Dashboard not found"})
                continue
            try:
                self.check_object_permissions(request, dashboard)
            except exceptions.PermissionDenied:
                skipped.append({"id": dashboard_id, "reason": "You do not have permission to edit this dashboard"})
                continue
            with transaction.atomic():
                serializer = self.get_serializer(
                    dashboard,
                    data={"deleted": True, "delete_insights": request.validated_data["delete_insights"]},
                    partial=True,
                    context=serializer_context,
                )
                serializer.is_valid(raise_exception=True)
                self.perform_update(serializer)
            deleted.append(dashboard_id)
            skipped_insights.extend(getattr(serializer, "_skipped_insight_ids", []))
        report_user_action(
            request.user,
            "dashboards bulk deleted",
            {
                "requested_count": len(ids),
                "deleted_count": len(deleted),
                "skipped_count": len(skipped),
                "delete_insights": request.validated_data["delete_insights"],
            },
            team=self.team,
            request=request,
        )
        return Response(
            DashboardBulkDeleteResponseSerializer(
                instance={"deleted": deleted, "skipped": skipped, "skipped_insights": skipped_insights}
            ).data
        )

    @tracer.start_as_current_span("DashboardViewSet.get_serializer_context")
    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        # Deferred: every insight and dashboard response carries this, but only payloads that
        # hold variables read it, so resolving it eagerly costs a query on every list request.
        context["insight_variables"] = SimpleLazyObject(lambda: insight_variables_for_team(self.team.pk))
        context["compute_surface"] = (
            ComputeSurface.DASHBOARD_MUTATE
            if self.action in {"create", "update", "partial_update"}
            else ComputeSurface.DASHBOARD_DETAIL
        )

        return context

    def get_serializer_class(self) -> type[BaseSerializer]:
        return DashboardBasicSerializer if self.action == "list" else DashboardSerializer

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        queryset = super().filter_queryset(queryset)

        search = self.request.query_params.get("search")
        if search:
            if len(search) > MAX_SEARCH_LENGTH:
                raise serializers.ValidationError(
                    {"search": f"Search query must be {MAX_SEARCH_LENGTH} characters or fewer."}
                )
            queryset = self._apply_search(queryset, search)

        tags = _parse_tags_filter(self.request.query_params.getlist("tags"))
        if tags:
            queryset = queryset.filter(tagged_items__tag__name__in=tagify_filter(tags)).distinct()

        folder = self.request.query_params.get("folder")
        if folder is not None:
            queryset = self._apply_folder_filter(queryset, folder)

        created_by = self.request.query_params.get("created_by")
        if created_by:
            try:
                queryset = queryset.filter(created_by__uuid=uuid.UUID(created_by))
            except ValueError:
                raise serializers.ValidationError({"created_by": "Must be a valid user UUID."})

        queryset = drop_similar_when_exact_exists(queryset)
        if self.action == "list" and self.request.query_params.get("ordering") == "-last_viewed_at":
            queryset = queryset.order_by(Coalesce("last_viewed_at", "created_at").desc(), "-id")
        return queryset

    @staticmethod
    def _apply_folder_filter(queryset: QuerySet, folder: str) -> QuerySet:
        # Keep dashboards whose default-surface, non-shortcut file system entry sits *directly* in `folder`
        # (an empty string means the project root). `depth` pins it to direct children so dashboards nested in
        # sub-folders don't leak in, and lets the filter ride the posthog_fs_team_s_typeref index via the
        # correlated ref lookup. Stored paths are already escaped, so the prefix comparison stays segment-safe.
        entries = FileSystem.objects.filter(
            surface_q(DEFAULT_SURFACE),
            team_id=OuterRef("team_id"),
            type="dashboard",
            ref=Cast(OuterRef("id"), output_field=CharField()),
            depth=len(split_path(folder)) + 1 if folder else 1,
        ).exclude(shortcut=True)
        if folder:
            entries = entries.filter(path__startswith=f"{folder}/")
        return queryset.filter(Exists(entries))

    @tracer.start_as_current_span("DashboardViewSet.list")
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        response = super().list(request, *args, **kwargs)
        # Record search-result cardinality so we can tune MIN_*_TRIGRAM_SIMILARITY from prod
        # telemetry — flag empty results (loosen) and high counts (tighten).
        if request.query_params.get("search"):
            data = response.data if isinstance(response.data, dict) else {}
            results_len = data.get("count", len(data.get("results", [])))
            span = trace.get_current_span()
            span.set_attribute("dashboard.search.result_count", results_len)
            span.set_attribute("dashboard.search.empty", results_len == 0)
        return response

    @staticmethod
    @tracer.start_as_current_span("DashboardViewSet._apply_search")
    def _apply_search(queryset: QuerySet, search: str) -> QuerySet:
        return apply_trigram_search(
            queryset,
            search,
            span_prefix="dashboard.search",
            fields=(NAME_FIELD, DESCRIPTION_FIELD),
            include_tag_search=True,
            tiebreakers=("-pinned", "name", "id"),
        )

    @tracer.start_as_current_span("DashboardViewSet.dangerously_get_queryset")
    def dangerously_get_queryset(self):
        # Dashboards are retrieved under /environments/ because they include team-specific query results,
        # but they are in fact project-level, rather than environment-level
        assert self.team.project_id is not None
        queryset = self.queryset.filter(team__project_id=self.team.project_id)

        if self.action == "bulk_delete":
            return queryset.exclude(deleted=True).select_related("team")

        # subscribe_nudge and activity_summary only read the dashboard's pk and name, so skip the folder/last-viewed
        # annotations, the sharing-configuration prefetch and the created_by join.
        # Team scoping is preserved by the filter above; the CanEditDashboard object permission
        # still gates the write.
        if self.action in ("subscribe_nudge", "activity_summary"):
            return queryset.exclude(deleted=True)

        if self.request.user.is_authenticated:
            queryset = queryset.alias(
                recent_dashboard_views=FilteredRelation(
                    "team__filesystemviewlog",  # team_id condition comes from "team__"
                    condition=(
                        Q(team__filesystemviewlog__user_id=self.request.user.id)
                        & Q(team__filesystemviewlog__type="dashboard")
                        & Q(team__filesystemviewlog__ref=Cast(F("id"), output_field=CharField()))
                    ),
                )
            ).annotate(last_viewed_at=F("recent_dashboard_views__viewed_at"))
        else:
            queryset = queryset.annotate(last_viewed_at=Value(None, output_field=DateTimeField()))

        # Annotate the project-tree folder each dashboard is filed under, so responses can expose it
        # without an extra round-trip. A single-valued correlated subquery against the file system —
        # backed by the posthog_fs_team_s_typeref index on (team_id, surface, type, ref) — keeps this cheap
        # and avoids the row multiplication a join could cause when shortcuts/multiple surfaces exist.
        # The default surface matches both NULL and "web" rows, so order by id to keep the picked path
        # stable when more than one non-shortcut entry exists for the same dashboard.
        entry_for_dashboard = dashboard_file_system_entries(OuterRef("team_id"), OuterRef("_ref_id"))
        queryset = queryset.annotate(_ref_id=Cast(F("id"), output_field=CharField())).annotate(
            _folder_path=Subquery(
                entry_for_dashboard.values("path")[:1],
                output_field=CharField(),
            ),
            # Same row as `_folder_path`, so a caller can move the dashboard without fetching the entry.
            _folder_id=Subquery(
                entry_for_dashboard.values("id")[:1],
                output_field=UUIDField(),
            ),
        )

        include_deleted = False
        if self.action in ("partial_update", "update") and hasattr(self, "request"):
            deleted_value = self.request.data.get("deleted")
            if deleted_value is not None:
                include_deleted = not str_to_bool(deleted_value)

        if not include_deleted:
            # a dashboard can be restored by patching {"deleted": False}
            queryset = queryset.exclude(deleted=True)

        queryset = queryset.prefetch_related("sharingconfiguration_set").select_related("created_by")

        # Add access level filtering for list actions
        queryset = self._filter_queryset_by_access_level(queryset)

        # Filter out generated dashboards if requested (for list action only)
        if self.action == "list" and self.request.query_params.get("exclude_generated") == "true":
            queryset = queryset.exclude(name__startswith=GENERATED_DASHBOARD_PREFIX)

        if self.action == "list" and self.request.query_params.get("pinned") == "true":
            queryset = queryset.filter(pinned=True).order_by(F("last_viewed_at").desc(nulls_last=True), "name", "id")

        # Allow filtering by creation_mode query param
        creation_mode = self.request.query_params.get("creation_mode")
        if creation_mode:
            queryset = queryset.filter(creation_mode=creation_mode)
        # Filter unlisted dashboards from general list unless explicitly requested
        # Direct ID lookups (detail action) are allowed through retrieve()
        elif self.action == "list":
            queryset = queryset.exclude(creation_mode="unlisted")

        return queryset

    @extend_schema(parameters=[VARIABLES_OVERRIDE_PARAM, FILTERS_OVERRIDE_PARAM, OMIT_TILE_RESULTS_PARAM])
    @monitor(feature=Feature.DASHBOARD, endpoint="dashboard", method="GET")
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        dashboard = self.get_object()

        access_method = dashboard_access_method(request)
        # Views during staff impersonation aren't the team's own activity - skip the write
        # so support sessions don't bump the team-facing "Last accessed" (it also feeds cache warming).
        if not is_impersonated(request):
            _record_dashboard_view(dashboard, access_method)
        serializer_context = self.get_serializer_context()
        serializer_context["dashboard_access_method"] = access_method
        v2_enabled = self._dashboard_v2_enabled(request)
        omit_results = str_to_bool(request.query_params.get("omit_tile_results")) and v2_enabled
        if omit_results:
            serializer_context["omit_insight_results"] = True
        serializer = DashboardSerializer(dashboard, context=serializer_context)
        data = serializer.data
        # The middleware reads this off the underlying Django request, not the DRF wrapper.
        request._request._pg_queries_labels = {  # type: ignore[attr-defined]
            # The gate alone switches on batched tile work, so it is labelled apart from result omission.
            "dashboard_v2": "true" if v2_enabled else "false",
            "omit_results": "true" if omit_results else "false",
            "sql_tiles": _sql_tile_bucket(data),
        }

        response = Response(data)

        # Track non-web reads (API/MCP/wizard/…) as a distinct event so programmatic
        # reads are measurable without inflating the web-only `dashboard viewed` metric.
        if get_event_source(request) != EventSource.WEB:
            report_user_action(
                request.user,
                "dashboard read",
                {"dashboard_id": dashboard.id, "creation_mode": dashboard.creation_mode},
                team=self.team,
                request=request,
            )

        return response

    # ******************************************
    # /projects/:id/dashboard/:id/stream_tiles
    # ******************************************
    @extend_schema(
        parameters=[
            VARIABLES_OVERRIDE_PARAM,
            FILTERS_OVERRIDE_PARAM,
            OpenApiParameter(
                "layoutSize",
                OpenApiTypes.STR,
                enum=["sm", "xs"],
                description=(
                    "Layout size for tile positioning. 'sm' (default) for standard, 'xs' for mobile. "
                    "The snake_case alias `layout_size` is also accepted for backward compatibility."
                ),
            ),
        ],
    )
    @action(methods=["GET"], detail=True, url_path="stream_tiles")
    def stream_tiles(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseBase:
        """Stream dashboard metadata and tiles via Server-Sent Events. Sends metadata first, then tiles as they are rendered."""
        dashboard = self.get_object()  # This will raise 404 if not found - let it bubble up normally

        # Do all database operations and data loading synchronously first
        access_method = dashboard_access_method(request)
        # Skip the "Last accessed" bump during staff impersonation (see retrieve)
        if not is_impersonated(request):
            _record_dashboard_view(dashboard, access_method)

        context = self.get_serializer_context()

        # Prepare metadata with initial tiles
        metadata_serializer = DashboardMetadataSerializer(dashboard, context=context)
        metadata_data = metadata_serializer.data

        # Create serializer context for tiles. Tiles are rendered with SafeJSONRenderer below,
        # so raw cached results (orjson.Fragment) are safe even though the negotiated renderer
        # is the SSE one.
        context.update(
            {
                "dashboard": dashboard,
                "dashboard_access_method": access_method,
                "raw_results_supported": True,
                "compute_surface": ComputeSurface.DASHBOARD_STREAM,
            }
        )

        # Get tiles with proper prefetch
        tiles = DashboardTile.dashboard_queryset(dashboard.tiles.all()).prefetch_related(*tile_insight_prefetches())

        layout_size = self._get_layout_size_from_request(request)

        sorted_tiles = sorted(
            tiles,
            key=lambda tile: (
                tile.layouts.get(layout_size, {}).get("y", 100),
                tile.layouts.get(layout_size, {}).get("x", 100),
            ),
        )

        context.update(tile_insights_context(sorted_tiles))

        # Each tile's query cache key reads the team's analytics configs. Read them here with the other
        # database reads, so that the tiles reuse the configs this Team instance loaded and the stream
        # below runs no queries for them.
        team_configs_for_cache_key(self.team)

        request_context = contextvars.copy_context()

        # Async generator that handles progressive tile serialization and streaming
        async def async_tile_stream_generator() -> AsyncGenerator[bytes]:
            renderer = SafeJSONRenderer()

            try:
                # Serialize the first 2 tiles (or fewer if dashboard has less) for inclusion in metadata
                initial_tiles = []
                initial_tile_count = min(2, len(sorted_tiles))

                for order in range(initial_tile_count):
                    tile = sorted_tiles[order]
                    try:
                        order_result, tile_data = await database_sync_to_async(
                            serialize_tile_in_request_context, thread_sensitive=True
                        )(request_context, tile, order, context)
                        initial_tiles.append(tile_data)
                    except Exception:
                        logger.exception("Error serializing initial dashboard tile", tile_id=tile.id)
                        # Add error tile to initial tiles
                        initial_tiles.append(
                            {
                                "id": tile.id,
                                "error": {"type": DASHBOARD_TILE_ERROR_TYPE, "message": DASHBOARD_TILE_ERROR_MESSAGE},
                            }
                        )

                metadata_data["tiles"] = initial_tiles

                metadata_json = renderer.render({"type": "metadata", "dashboard": metadata_data}).decode()
                yield f"data: {metadata_json}\n\n".encode()

                # Stream remaining tiles (starting from tile 2 if we have more than 2 tiles)
                for order in range(initial_tile_count, len(sorted_tiles)):
                    tile = sorted_tiles[order]
                    try:
                        order_result, tile_data = await database_sync_to_async(
                            serialize_tile_in_request_context, thread_sensitive=True
                        )(request_context, tile, order, context)
                        tile_json = renderer.render({"type": "tile", "order": order, "tile": tile_data}).decode()
                        yield f"data: {tile_json}\n\n".encode()
                    except Exception:
                        # Tile-shaped, not {type:"error"}: the frontend's streamTiles routes
                        # {type:"error"} to onError (a transient toast) and drops the tile.
                        logger.exception("Error serializing dashboard tile", tile_id=tile.id)
                        error_tile_json = renderer.render(
                            {
                                "type": "tile",
                                "order": order,
                                "tile": {
                                    "id": tile.id,
                                    "error": {
                                        "type": DASHBOARD_TILE_ERROR_TYPE,
                                        "message": DASHBOARD_TILE_ERROR_MESSAGE,
                                    },
                                },
                            }
                        ).decode()
                        yield f"data: {error_tile_json}\n\n".encode()

                # Send completion signal
                complete_json = renderer.render({"type": "complete"}).decode()
                yield f"data: {complete_json}\n\n".encode()

            except Exception:
                logger.exception("Error streaming dashboard tiles")
                error_json = renderer.render({"type": "error", "error": DASHBOARD_STREAM_ERROR_MESSAGE}).decode()
                yield f"data: {error_json}\n\n".encode()

        return sse_streaming_response(
            async_tile_stream_generator()
            if settings.SERVER_GATEWAY_INTERFACE == "ASGI"
            else async_to_sync(lambda: async_tile_stream_generator()),
            endpoint="dashboard_tile_stream",
        )

    @extend_schema(
        parameters=[DashboardQuerySharingParamsSerializer, FILTERS_OVERRIDE_PARAM, VARIABLES_OVERRIDE_PARAM],
        responses={(200, "text/event-stream"): DashboardQuerySharingEventSerializer},
        description="Experimentally refresh insight tiles. Each SSE data frame contains one event of the response schema.",
    )
    # Tile events carry full insight payloads, so the metadata scopes apply on top of running queries.
    @action(methods=["GET"], detail=True, required_scopes=["dashboard:read", "insight:read", "query:read"])
    def stream_query_results(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseBase:
        share_queries = not request.user.is_anonymous and is_query_sharing_enabled(self.team)
        if not share_queries and not self._dashboard_v2_enabled(request):
            raise exceptions.PermissionDenied("Dashboard query sharing is not enabled.")
        params = DashboardQuerySharingParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        dashboard = self.get_object()
        tile_ids = params.validated_data["tile_ids"]
        tiles = list(
            DashboardTile.dashboard_queryset(
                dashboard.tiles.filter(id__in=tile_ids, insight__isnull=False)
            ).prefetch_related(*tile_insight_prefetches())
        )
        if {tile.id for tile in tiles} != set(tile_ids):
            raise exceptions.ValidationError("Every tile must be an insight tile on this dashboard.")
        context = self.get_serializer_context()
        if context.get("is_shared"):
            raise exceptions.PermissionDenied("Shared dashboards cannot use query sharing.")
        # Dashboards are project-wide, so each insight is resolved against its own environment's rules, not the URL's.
        insights_by_team: dict[int, list[Model]] = {}
        for tile in tiles:
            insights_by_team.setdefault(tile.insight.team_id, []).append(tile.insight)
        access_by_team = self.user_access_control.for_team_ids(insights_by_team.keys())
        for team_id, team_insights in insights_by_team.items():
            access_by_team[team_id].preload_object_access_controls(team_insights)
        context["insight_variables"] = list(context["insight_variables"])
        access_method = dashboard_access_method(request)
        record_dashboard_access(access_method)
        context.update(
            request=request,
            dashboard=dashboard,
            dashboard_access_method=access_method,
            require_parsed_results=True,
            compute_surface=ComputeSurface.DASHBOARD_RUN_INSIGHTS,
        )
        context.update(tile_insights_context(tiles))
        by_id = {tile.id: tile for tile in tiles}
        cached: DashboardQuerySharingCachedEvent | None = None
        compute_ids = tile_ids
        if params.validated_data["cached_first"]:
            cached = board_stream_cached_event(
                self._read_cached_tiles(request, dashboard, tile_ids),
                force=params.validated_data["refresh"] == DashboardSharingRefreshType.FORCE_BLOCKING,
            )
            compute_ids = cached.pending
        order_of = {tile_id: order for order, tile_id in enumerate(tile_ids)}
        jobs: list[Callable[[], DashboardQuerySharingTileEvent]] = []
        for tile_id in compute_ids:
            tile = by_id[tile_id]
            level = access_by_team[tile.insight.team_id].get_user_access_level(tile.insight)
            if not level or not access_level_satisfied_for_resource("insight", level, "viewer"):
                jobs.append(partial(_shared_tile_access_denied, tile_id))
            else:
                jobs.append(partial(_serialize_shared_tile, tile, order_of[tile_id], context))
        stream = query_results_stream(
            jobs=jobs,
            team_id=self.team.pk,
            query_id=str(params.validated_data["client_query_id"]),
            share_queries=share_queries,
            asynchronous=settings.SERVER_GATEWAY_INTERFACE == "ASGI",
            debug_tile_ids=compute_ids if params.validated_data["debug"] else (),
            cached=cached,
        )
        return sse_streaming_response(stream, endpoint="dashboard_query_sharing")

    def _get_layout_size_from_request(self, request: Request) -> str:
        """Extract layout size parameter from request."""
        layout_size = "sm"

        if request and hasattr(request, "query_params"):
            # Check for both camelCase (from frontend) and snake_case (for compatibility)
            layout_size = request.query_params.get("layoutSize") or request.query_params.get("layout_size") or "sm"
            if layout_size not in ["sm", "xs"]:
                layout_size = "sm"  # fallback to sm if invalid value

        return layout_size

    @extend_schema(request=MoveTileRequestSerializer, responses={200: DashboardSerializer})
    @action(methods=["PATCH", "POST"], detail=True, required_scopes=["dashboard:write"])
    def move_tile(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # TODO could things be rearranged so this is  PATCH call on a resource and not a custom endpoint?
        from_dashboard = self.get_object()
        move_serializer = MoveTileRequestSerializer(data=request.data)
        move_serializer.is_valid(raise_exception=True)
        to_dashboard = move_serializer.validated_data["to_dashboard"]
        tile_id = move_serializer.validated_data["tile"]["id"]

        to_dashboard_obj = get_object_or_404(Dashboard, id=to_dashboard, team__project_id=self.team.project_id)
        self.check_object_permissions(request, to_dashboard_obj)
        request_user = cast(User, request.user)
        user_access_control = UserAccessControl(user=request_user, team=self.team)
        try:
            with transaction.atomic():
                _lock_dashboard_row(to_dashboard_obj)
                _lock_insights_of(DashboardTile.objects.filter(dashboard_id=from_dashboard.pk, id=tile_id))
                # Locked so a concurrent PATCH can't change the overrides between the check and the move.
                tile = get_object_or_404(
                    DashboardTile.objects.select_for_update(of=("self",)).select_related("widget", "insight"),
                    dashboard_id=from_dashboard.pk,
                    id=tile_id,
                    dashboard__team__project_id=self.team.project_id,
                )
                if tile.widget_id is not None:
                    if tile.widget is None:
                        raise exceptions.ValidationError("Widget tile is missing its widget.")
                    DashboardSerializer._check_widget_tile_product_access(tile.widget, user_access_control)
                if tile.insight is not None and not _can_view_insight(tile.insight):
                    raise exceptions.PermissionDenied("You don't have permission to view this insight.")
                _check_tile_deliverable(request_user, to_dashboard_obj, tile, user_access_control)
                tile.prepare_move_to_dashboard(to_dashboard)
                tile.dashboard_id = to_dashboard
                # Destination is scoped to the current project; align team_id when moving within it.
                tile.team_id = to_dashboard_obj.team_id
                if to_dashboard_obj.pk != from_dashboard.pk:
                    tile.group_key = None
                tile.save(update_fields=["dashboard_id", "team_id", "group_key"])
        except DjangoValidationError:
            logger.exception("validation_error_while_moving_dashboard_tile")
            raise exceptions.ValidationError("Invalid request data for moving tile.")

        serializer = DashboardSerializer(
            from_dashboard,
            context=self.get_serializer_context(),
        )
        return Response(serializer.data)

    @extend_schema(request=CopyDashboardTileRequestSerializer, responses={200: DashboardSerializer})
    @action(methods=["POST"], detail=True, required_scopes=["dashboard:write"])
    def copy_tile(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Copy an existing dashboard tile to another dashboard (insight, text card, or widget tile)."""
        destination = self.get_object()
        if destination.deleted:
            raise exceptions.NotFound()

        serializer = CopyDashboardTileRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        from_dashboard_id = serializer.validated_data["fromDashboardId"]
        tile_id = serializer.validated_data["tileId"]

        if from_dashboard_id == destination.pk:
            raise exceptions.ValidationError("Destination must be a different dashboard than the source.")

        source_dashboard = get_object_or_404(Dashboard, id=from_dashboard_id, team__project_id=self.team.project_id)
        user_access_control = UserAccessControl(user=cast(User, request.user), team=self.team)
        if not user_access_control.check_access_level_for_object(source_dashboard, "viewer"):
            raise exceptions.PermissionDenied("You don't have permission to view the source dashboard.")

        tile = get_object_or_404(
            DashboardTile.objects.select_related("widget"),
            dashboard_id=from_dashboard_id,
            id=tile_id,
            dashboard__team__project_id=self.team.project_id,
        )

        try:
            with transaction.atomic():
                _lock_dashboard_row(destination)
                self._copy_tile_to(request, tile, destination, user_access_control)
        except DjangoValidationError:
            logger.warning("validation_error_while_copying_dashboard_tile", exc_info=True)
            raise exceptions.ValidationError("Unable to copy tile due to invalid data.")
        except IntegrityError:
            raise exceptions.ValidationError(
                "This insight is already on the destination dashboard."
                if tile.insight is not None
                else "This text card is already on the destination dashboard."
            )

        return Response(
            DashboardSerializer(
                get_object_or_404(Dashboard, id=destination.pk, team__project_id=self.team.project_id),
                context=self.get_serializer_context(),
            ).data
        )

    @staticmethod
    def _copy_tile_to(
        request: Request, tile: DashboardTile, destination: Dashboard, user_access_control: UserAccessControl
    ) -> None:
        user = cast(User, request.user)
        _lock_insights_of(DashboardTile.objects.filter(pk=tile.pk))
        # Locked and read again, so that the overrides checked here are the overrides the copy writes.
        try:
            tile.refresh_from_db(
                from_queryset=DashboardTile.objects.select_for_update(of=("self",)).filter(
                    dashboard_id=tile.dashboard_id
                )
            )
        except DashboardTile.DoesNotExist:
            raise exceptions.ValidationError(
                "The tile is no longer on the source dashboard. Refresh the dashboard and try again."
            )
        if tile.widget_id is not None:
            if tile.widget is None:
                raise exceptions.ValidationError("Widget tile is missing its widget.")
            DashboardSerializer._check_widget_tile_product_access(tile.widget, user_access_control)
            # The widget clone checks the overrides it copies.
            DashboardSerializer._clone_widget_tile_to_dashboard(tile, destination, user, keep_group_key=False)
            return

        if tile.insight is not None:
            if not _can_view_insight(tile.insight):
                raise exceptions.PermissionDenied("You don't have permission to view this insight.")
            if DashboardTile.objects.filter(dashboard=destination, insight=tile.insight).exists():
                raise exceptions.ValidationError("This insight is already on the destination dashboard.")
        elif tile.text is not None:
            if DashboardTile.objects.filter(dashboard=destination, text=tile.text).exists():
                raise exceptions.ValidationError("This text card is already on the destination dashboard.")
        else:
            raise exceptions.ValidationError("Only insight, text, and widget tiles can be copied between dashboards.")
        _check_tile_deliverable(user, destination, tile, user_access_control)

        tile.copy_to_dashboard(destination, keep_group_key=False)

    def _copy_group_tiles(self, request: Request, destination: Dashboard, source_id: int, group_key: str) -> None:
        if source_id == destination.pk:
            raise exceptions.ValidationError("Destination must be a different dashboard than the source.")

        source = get_object_or_404(Dashboard, id=source_id, team__project_id=self.team.project_id, deleted=False)
        access = UserAccessControl(user=cast(User, request.user), team=self.team)
        if not access.check_access_level_for_object(source, "viewer"):
            raise exceptions.PermissionDenied("You don't have permission to view the source dashboard.")
        new_key = uuid.uuid4().hex
        try:
            with transaction.atomic():
                # Without this lock, two copies into the same dashboard would overwrite each other's groups.
                try:
                    destination.refresh_from_db(
                        fields=["customization", "filters", "variables"],
                        from_queryset=Dashboard.objects.select_for_update(no_key=True),
                    )
                except Dashboard.DoesNotExist:
                    raise exceptions.NotFound()
                _lock_insights_of(DashboardTile.objects.filter(dashboard=source, group_key=group_key))
                # Locked, so that the overrides checked here are the overrides the copy writes.
                tiles = list(
                    DashboardTile.objects.select_for_update(of=("self",))
                    .filter(dashboard=source, group_key=group_key)
                    .select_related("insight", "widget")
                    .order_by("id")
                )
                if not tiles:
                    raise exceptions.NotFound("Tile group not found.")
                source_tops = {
                    size: min(tile.layouts[size].get("y", 0) for tile in tiles if size in tile.layouts)
                    for size in ("sm", "xs")
                    if any(size in tile.layouts for tile in tiles)
                }
                for tile in tiles:
                    if tile.widget_id:
                        if tile.widget is None:
                            raise exceptions.ValidationError("Widget tile is missing its widget.")
                        DashboardSerializer._check_widget_tile_product_access(tile.widget, access)
                    elif tile.insight_id:
                        insight = tile.insight
                        if insight is None:
                            raise exceptions.ValidationError("Insight tile is missing its insight.")
                        if not _can_view_insight(insight):
                            raise exceptions.PermissionDenied(
                                "You don't have permission to view an insight in this group."
                            )
                        if DashboardTile.objects.filter(dashboard=destination, insight_id=tile.insight_id).exists():
                            raise exceptions.ValidationError(
                                "An insight in this group is already on the destination dashboard."
                            )
                    elif tile.text_id:
                        if DashboardTile.objects.filter(dashboard=destination, text_id=tile.text_id).exists():
                            raise exceptions.ValidationError(
                                "A text card in this group is already on the destination dashboard."
                            )
                    elif tile.button_tile_id:
                        if DashboardTile.objects.filter(
                            dashboard=destination, button_tile_id=tile.button_tile_id
                        ).exists():
                            raise exceptions.ValidationError(
                                "A button in this group is already on the destination dashboard."
                            )
                    else:
                        raise exceptions.ValidationError("This group contains an empty tile.")
                    _check_tile_deliverable(cast(User, request.user), destination, tile, access)
                groups = stored_groups(destination.customization)
                if len(groups) >= MAX_GROUPS:
                    raise exceptions.ValidationError({"groups": f"A dashboard can have at most {MAX_GROUPS} groups."})
                destination_tiles = list(DashboardTile.objects.filter(dashboard=destination).only("layouts"))
                destination_bottoms = {
                    size: max(
                        (
                            tile.layouts[size].get("y", 0) + tile.layouts[size].get("h", 0)
                            for tile in destination_tiles
                            if size in tile.layouts
                        ),
                        default=0,
                    )
                    for size in source_tops
                }
                for tile in tiles:
                    if tile.widget_id:
                        copied = DashboardSerializer._clone_widget_tile_to_dashboard(
                            tile, destination, cast(User, request.user), keep_group_key=False
                        )
                        copied.group_key = new_key
                    else:
                        copied = tile.copy_to_dashboard(destination, keep_group_key=False)
                        copied.group_key = new_key
                    copied.layouts = {
                        size: {**layout, "y": layout.get("y", 0) - source_tops[size] + destination_bottoms[size]}
                        if size in source_tops
                        else layout
                        for size, layout in tile.layouts.items()
                    }
                    copied.save(update_fields=["group_key", "layouts"])
                groups[new_key] = stored_groups(source.customization).get(group_key, {})
                destination.customization = _with_groups(
                    normalize_dashboard_customization(destination.customization), groups
                )
                destination.save(update_fields=["customization"])
        except (DjangoValidationError, IntegrityError):
            raise exceptions.ValidationError("Unable to copy this group to the destination dashboard.")

    @extend_schema(request=CopyDashboardGroupRequestSerializer, responses={200: DashboardSerializer})
    @action(methods=["POST"], detail=True, required_scopes=["dashboard:write"])
    def copy_group(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Copy a group of tiles and its settings to another dashboard."""
        destination = self.get_object()
        if destination.deleted:
            raise exceptions.NotFound()
        serializer = CopyDashboardGroupRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        source_id = serializer.validated_data["fromDashboardId"]
        with _customization_rejected_as_400():
            group_key = normalized_group_key(serializer.validated_data["groupKey"])
        self._copy_group_tiles(request, destination, source_id, group_key)

        return Response(DashboardSerializer(destination, context=self.get_serializer_context()).data)

    @extend_schema(request=ReorderTilesRequestSerializer, responses={200: DashboardSerializer})
    @action(methods=["POST"], detail=True, required_scopes=["dashboard:write"])
    def reorder_tiles(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        dashboard = self.get_object()
        if dashboard.deleted:
            raise exceptions.NotFound()
        serializer = ReorderTilesRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tile_order: list[int] = serializer.validated_data["tile_order"]
        layout_mode = ReorderLayout(serializer.validated_data["layout"])

        if len(tile_order) != len(set(tile_order)):
            return Response(
                {"detail": "tile_order must contain unique tile IDs"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tiles = DashboardTile.objects.filter(dashboard=dashboard, id__in=tile_order)
        tile_map = {tile.id: tile for tile in tiles}

        missing = set(tile_order) - set(tile_map.keys())
        if missing:
            return Response(
                {"detail": f"Tile IDs not found on this dashboard: {sorted(missing)}"},
                status=status.HTTP_404_NOT_FOUND,
            )

        _apply_reorder_layout(tile_order, tile_map, layout_mode)

        DashboardTile.objects.bulk_update(tile_map.values(), ["layouts"])

        return Response(DashboardSerializer(dashboard, context=self.get_serializer_context()).data)

    @extend_schema(
        request=CreateTextTileRequestSerializer,
        responses={201: DashboardTileSerializer},
    )
    @action(methods=["POST"], detail=True, required_scopes=["dashboard:write"])
    def create_text_tile(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Add a markdown text tile to a dashboard.

        Text tiles render as markdown blocks on the dashboard — useful as section headings, dividers,
        or annotations between insight tiles to give the dashboard structure.
        """
        dashboard = self.get_object()
        if dashboard.deleted:
            raise exceptions.NotFound()

        serializer = CreateTextTileRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        user = cast(User, request.user)
        with transaction.atomic():
            text = Text.objects.create(
                body=validated["body"],
                agent_context=validated.get("agent_context"),
                team=dashboard.team,
                created_by=user,
                last_modified_at=now(),
            )
            tile_data: dict[str, Any] = {}
            if "layouts" in validated:
                tile_data["layouts"] = validated["layouts"]
            if "color" in validated:
                tile_data["color"] = validated["color"]
            tile, _ = DashboardSerializer._upsert_tile(dashboard, tile_data, text=text)

        return Response(
            DashboardTileSerializer(tile, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        request=UpdateTextTileRequestSerializer,
        responses={200: DashboardTileSerializer},
    )
    @action(methods=["POST"], detail=True, required_scopes=["dashboard:write"])
    def update_text_tile(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Update the markdown body, layout, or color of an existing text tile on a dashboard."""
        dashboard = self.get_object()
        if dashboard.deleted:
            raise exceptions.NotFound()

        serializer = UpdateTextTileRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        tile = get_object_or_404(
            DashboardTile,
            id=validated["tile_id"],
            dashboard=dashboard,
            dashboard__team__project_id=self.team.project_id,
        )
        if tile.text is None:
            raise exceptions.ValidationError("Tile is not a text tile.")

        user = cast(User, request.user)
        with transaction.atomic():
            text_fields = [field for field in ("body", "agent_context") if field in validated]
            if text_fields:
                try:
                    text = _copy_text_if_shared(tile)
                except DashboardTile.DoesNotExist:
                    raise exceptions.NotFound()
                for field in text_fields:
                    setattr(text, field, validated[field])
                text.last_modified_by = user
                text.last_modified_at = now()
                text.save(update_fields=[*text_fields, "last_modified_by", "last_modified_at"])

            tile_updates: list[str] = []
            if "layouts" in validated:
                tile.layouts = validated["layouts"]
                tile_updates.append("layouts")
            if "color" in validated:
                tile.color = validated["color"]
                tile_updates.append("color")
            if tile_updates:
                tile.save(update_fields=tile_updates)

        tile.refresh_from_db()
        return Response(DashboardTileSerializer(tile, context=self.get_serializer_context()).data)

    @extend_schema(
        operation_id="dashboards_delete_tile",
        request=DeleteTileRequestSerializer,
        responses={204: None},
    )
    @action(methods=["POST"], detail=True, required_scopes=["dashboard:write"])
    def delete_tile(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Soft-delete a single tile from a dashboard.

        Works for text, insight, and button tiles. The underlying Insight, Text, or ButtonTile
        object is preserved — only the dashboard tile is hidden. To delete the entire dashboard,
        use the dashboard delete endpoint instead.
        """
        dashboard = self.get_object()
        if dashboard.deleted:
            raise exceptions.NotFound()

        serializer = DeleteTileRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tile_id = serializer.validated_data["tile_id"]

        tile = get_object_or_404(
            DashboardTile,
            id=tile_id,
            dashboard=dashboard,
            dashboard__team__project_id=self.team.project_id,
        )
        insight = tile.insight
        insight_dashboards_before = _insight_dashboard_refs(insight) if insight is not None else []
        # Collapse the vertical gap the removed tile leaves, matching the dashboard UI
        # (react-grid-layout compacts upward on render but never persists it).
        with transaction.atomic():
            tile.deleted = True
            tile.save(update_fields=["deleted"])

            remaining = list(DashboardTile.objects.filter(dashboard=dashboard))
            changed_ids = _compact_tile_layouts(remaining)
            if changed_ids:
                DashboardTile.objects.bulk_update(
                    [remaining_tile for remaining_tile in remaining if remaining_tile.id in changed_ids],
                    ["layouts"],
                )

        _report_dashboard_tile_removed(
            user=cast(User, request.user),
            dashboard=dashboard,
            tile=tile,
            request=request,
        )
        if insight is not None:
            _log_insight_dashboards_change(
                request=request,
                insight=insight,
                dashboards_before=insight_dashboards_before,
                dashboards_after=[ref for ref in insight_dashboards_before if ref["id"] != dashboard.id],
            )

        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(
        request_serializer=AddInsightToDashboardRequestSerializer,
        responses={200: DashboardTileBasicSerializer},
        description=(
            "Place an existing insight on this dashboard as a new tile. Requires edit access to the dashboard "
            "and view access to the insight. Returns the tile. Adding an insight the dashboard already shows "
            "returns its tile unchanged, and adding one that was removed from the dashboard restores its tile "
            "with its old layout. To take an insight off a dashboard, use delete_tile."
        ),
    )
    @action(methods=["POST"], detail=True, required_scopes=["dashboard:write", "insight:read"])
    def add_insight(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        dashboard = self.get_object()
        if dashboard.deleted:
            raise exceptions.NotFound()

        insight = viewable_insight_or_404(
            team_id=dashboard.team_id,
            insight_id=request.validated_data["insight_id"],
            user_access_control=self.user_access_control,
        )

        user = cast(User, request.user)
        insight_dashboards_before = _insight_dashboard_refs(insight)
        try:
            with transaction.atomic():
                placed = add_insight_to_dashboard(
                    insight_id=insight.id,
                    insight_team_id=insight.team_id,
                    query=insight.query,
                    dashboard_id=dashboard.id,
                    user=user,
                    user_access_control=self.user_access_control,
                )
        except CannotAddToDashboard:
            raise exceptions.PermissionDenied("You don't have permission to add insights to this dashboard.")

        if placed.added:
            _report_dashboard_tile_added(
                user=user, dashboard=dashboard, tile_type="insight", insight=insight, request=request
            )
            _log_insight_dashboards_change(
                request=request,
                insight=insight,
                dashboards_before=insight_dashboards_before,
                dashboards_after=[*insight_dashboards_before, {"id": dashboard.id, "name": dashboard.name}],
            )

        return Response(DashboardTileBasicSerializer(DashboardTile.objects.get(pk=placed.id)).data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "refresh",
                OpenApiTypes.STR,
                enum=["force_cache", "blocking", "force_blocking"],
                description=(
                    "Cache behavior. 'force_cache' (default) serves from cache even if stale. "
                    "'blocking' uses cache if fresh, otherwise recalculates. "
                    "'force_blocking' always recalculates."
                ),
            ),
            OpenApiParameter(
                "output_format",
                OpenApiTypes.STR,
                enum=["optimized", "json"],
                description=(
                    "'optimized' (default) returns LLM-friendly formatted text per insight, bounded by "
                    "max_result_chars. 'json' returns the raw query result objects, unbounded."
                ),
            ),
            OpenApiParameter(
                "tile_ids",
                OpenApiTypes.STR,
                description=(
                    "Comma-separated dashboard tile IDs to run. Defaults to every insight tile on the "
                    "dashboard. Use it to read one tile without receiving the others. An ID that is not on "
                    "this dashboard is rejected."
                ),
            ),
            OpenApiParameter(
                "max_result_chars",
                OpenApiTypes.INT,
                description=(
                    "Per-tile character budget for 'optimized' output, truncation marker included. A longer "
                    "table keeps its header and both ends, and names how many rows were dropped from the "
                    f"middle. Defaults to {RUN_INSIGHTS_DEFAULT_MAX_RESULT_CHARS}; pass 0 for the whole table, "
                    f"or {RUN_INSIGHTS_MIN_TILE_CHARS} or more, since a smaller budget cannot carry the marker. "
                    "Ignored when output_format is 'json'. Any value above zero is also held down to what the "
                    f"response has left of its {RUN_INSIGHTS_MAX_TOTAL_CHARS} character budget, and tiles past "
                    "that budget are not run."
                ),
            ),
            VARIABLES_OVERRIDE_PARAM,
            FILTERS_OVERRIDE_PARAM,
        ],
        responses={200: RunInsightsResponseSerializer},
    )
    @action(methods=["GET"], detail=True, required_scopes=["query:read"])
    def run_insights(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Run all insights on a dashboard and return their results."""
        dashboard = self.get_object()
        output_format = request.query_params.get("output_format", "optimized")
        requested_tile_ids = parse_tile_ids(request.query_params.get("tile_ids"))
        max_result_chars = (
            parse_max_result_chars(request.query_params.get("max_result_chars")) if output_format == "optimized" else 0
        )

        access_method = dashboard_access_method(request)
        record_dashboard_access(access_method)

        context = self.get_serializer_context()
        context["dashboard"] = dashboard
        context["dashboard_access_method"] = access_method
        context["compute_surface"] = ComputeSurface.DASHBOARD_RUN_INSIGHTS
        # _format_insight_for_llm consumes results as Python data, so raw cached
        # result bytes (orjson.Fragment) must not be used here.
        context["require_parsed_results"] = True

        tiles = DashboardTile.dashboard_queryset(dashboard.tiles.all()).prefetch_related(
            Prefetch(
                "insight__tagged_items",
                queryset=TaggedItem.objects.select_related("tag"),
                to_attr="prefetched_tags",
            ),
        )

        # Order over every tile first, so a tile_ids subset keeps the dashboard's own ordering.
        ordered_tiles = list(enumerate(DashboardTile.sort_tiles_by_layout(tiles, "sm")))
        if requested_tile_ids:
            wanted_tile_ids = set(requested_tile_ids)
            unknown_ids = sorted(wanted_tile_ids - {tile.id for _, tile in ordered_tiles})
            if unknown_ids:
                raise exceptions.ValidationError(
                    f"These tile IDs are not on this dashboard: {', '.join(str(tile_id) for tile_id in unknown_ids)}. "
                    "Read the dashboard to see the tiles it has."
                )
            ordered_tiles = [(order, tile) for order, tile in ordered_tiles if tile.id in wanted_tile_ids]

        # Narrowing to runnable tiles here lets the budget path count what it leaves out.
        insight_tiles = [
            (order, tile, tile.insight) for order, tile in ordered_tiles if tile.insight and tile.insight.query
        ]

        restricted_levels = self._restricted_insight_levels([(tile, insight) for _, tile, insight in insight_tiles])

        tile_results = []
        used_chars = 0
        for index, (order, tile, insight) in enumerate(insight_tiles):
            if tile.id in restricted_levels:
                tile_results.append(
                    {
                        "id": tile.id,
                        "insight": {
                            "id": insight.id,
                            "short_id": insight.short_id,
                            "user_access_level": restricted_levels[tile.id],
                        },
                        "order": order,
                        "last_refresh": None,
                        "is_cached": False,
                    }
                )
                continue

            if output_format == "optimized" and not tile_fits_response_budget(used_chars):
                # Budget markers carry the insight name, so restricted tiles stay out of them.
                tile_results.extend(
                    unrun_tile_results(
                        [
                            (unrun_order, unrun_tile.id, unrun_insight)
                            for unrun_order, unrun_tile, unrun_insight in insight_tiles[index:]
                            if unrun_tile.id not in restricted_levels
                        ]
                    )
                )
                break

            tile_context = {**context, "dashboard_tile": tile, "order": order}
            tile_serializer = DashboardTileResultSerializer(tile, context=tile_context)
            tile_data = tile_serializer.data

            if output_format == "optimized":
                insight_data = tile_data.get("insight") or {}
                raw_result = insight_data.get("result")
                if insight_data and raw_result is not None:
                    # The serializer memoizes the insight result, so this reads the response it just rendered.
                    insight_result = cast(InsightResultSerializer, tile_serializer.fields["insight"]).insight_result(
                        insight
                    )
                    formatted = self._format_insight_for_llm(insight, insight_data, insight_result)
                    if formatted is None:
                        # No formatter covers this query type, so the raw result still has to be bounded.
                        formatted = render_unsupported_result(raw_result)
                    formatted = bound_formatted_result(
                        formatted,
                        tile_id=tile.id,
                        max_chars=tile_budget(max_result_chars, used_chars),
                    )
                    insight_data["result"] = formatted
                    used_chars += len(formatted)

            tile_results.append(tile_data)

        return Response({"results": tile_results})

    def _restricted_insight_levels(self, tiles: builtins.list[tuple[DashboardTile, Insight]]) -> dict[int, str]:
        """Access levels below viewer, keyed by tile ID, for the insights of these tiles."""
        # Insight access is independent of dashboard access: a viewer of this dashboard may still be
        # restricted on individual insights. Mask those tiles before any query runs. Dashboards are project-wide,
        # so each insight is resolved against its own environment's rules, not the URL's.
        insights_by_team: dict[int, list[Model]] = {}
        for _, insight in tiles:
            insights_by_team.setdefault(insight.team_id, []).append(insight)
        access_by_team = self.user_access_control.for_team_ids(insights_by_team.keys())
        for team_id, team_insights in insights_by_team.items():
            access_by_team[team_id].preload_object_access_controls(team_insights)
        restricted_levels: dict[int, str] = {}
        for tile, insight in tiles:
            user_access_level = access_by_team[insight.team_id].get_user_access_level(insight)
            if user_access_level and not access_level_satisfied_for_resource("insight", user_access_level, "viewer"):
                restricted_levels[tile.id] = user_access_level
        return restricted_levels

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "tile_ids",
                OpenApiTypes.STR,
                required=True,
                description=(
                    "Comma-separated dashboard tile IDs to read, at most "
                    f"{MAX_CACHED_TILES_BATCH_SIZE}. Results come back in this order."
                ),
            ),
            VARIABLES_OVERRIDE_PARAM,
            FILTERS_OVERRIDE_PARAM,
            OpenApiParameter(
                "format",
                OpenApiTypes.STR,
                enum=["json", "frames"],
                description=(
                    "'frames' returns chart-ready frames instead of `insight.result` for trends line, area and "
                    "bar tiles and for metrics tiles. Other tiles keep their result, with `format` 'result'."
                ),
            ),
        ],
        responses={200: CachedTilesResponseSerializer},
    )
    @action(
        methods=["GET"],
        detail=True,
        url_path="cached_tiles",
        required_scopes=["dashboard:read", "insight:read"],
        renderer_classes=[SafeJSONRenderer, FramesRenderer],
    )
    def cached_tiles(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Read the cached results of several insight tiles in one request. Never runs a query: a tile with
        nothing cached comes back as a miss, to be loaded through the insight endpoint."""
        if not self._dashboard_v2_enabled(request):
            raise exceptions.NotFound()
        tile_ids = self._requested_tile_ids(request)
        return Response({"results": self._read_cached_tiles(request, self.get_object(), tile_ids)})

    @staticmethod
    def _requested_tile_ids(request: Request) -> builtins.list[int]:
        # Covers the body as well as the query string: `resolve_execution_mode` honors either.
        if refresh_param_present(request):
            raise exceptions.ValidationError({"refresh": "This endpoint only reads cached results."})
        tile_ids = parse_tile_ids(request.query_params.get("tile_ids"))
        if not tile_ids:
            raise exceptions.ValidationError({"tile_ids": "tile_ids is required."})
        if len(tile_ids) > MAX_CACHED_TILES_BATCH_SIZE:
            raise exceptions.ValidationError(
                {"tile_ids": f"Request at most {MAX_CACHED_TILES_BATCH_SIZE} tiles at a time."}
            )
        return tile_ids

    def _dashboard_v2_enabled(self, request: Request) -> bool:
        return dashboard_v2_enabled(self.team, request.user)

    def _read_cached_tiles(
        self, request: Request, dashboard: Dashboard, tile_ids: builtins.list[int]
    ) -> builtins.list[dict[str, Any]]:
        tiles_by_id = {
            tile.id: (tile, insight)
            for tile in DashboardTile.dashboard_queryset(dashboard.tiles.filter(id__in=tile_ids))
            if (insight := tile.insight) is not None and insight.query is not None
        }
        restricted_levels = self._restricted_insight_levels(list(tiles_by_id.values()))

        context = self.get_serializer_context()
        context["dashboard"] = dashboard
        context["dashboard_access_method"] = dashboard_access_method(request)
        context["compute_surface"] = ComputeSurface.DASHBOARD_CACHED_TILES
        wants_frames = request.query_params.get("format") == FramesRenderer.format
        # Built once: a serializer per tile deep-copies every declared insight field each time.
        insight_serializer = CachedTileInsightResultSerializer(context=context)

        def tile_insight(tile_id: int) -> Insight:
            tile, insight = tiles_by_id[tile_id]
            context["dashboard_tile"] = tile
            # Frames are built from the parsed result, not the raw cached bytes.
            context["require_parsed_results"] = wants_frames and requires_parsed_result(insight.query)
            return insight

        tile_formats: dict[int, dict[str, Any]] = {}

        def serialize_tile(tile_id: int) -> dict[str, Any]:
            insight = tile_insight(tile_id)
            insight_data = insight_serializer.to_representation(insight)
            if wants_frames and insight_data.get("is_cached"):
                # Built here, while the serializer still holds this tile's result from the batched cache read.
                tile_formats[tile_id] = cached_tile_format(
                    insight_data,
                    insight_serializer.effective_query(insight),
                    insight_serializer.insight_result(insight),
                )
            return insight_data

        results = read_cached_tiles(
            team=self.team,
            user=cast(User, request.user),
            tile_ids=tile_ids,
            found_tile_ids=tiles_by_id.keys(),
            forbidden_tile_ids=restricted_levels.keys(),
            plan_tile=lambda tile_id: insight_serializer.plan_tile_query(tile_insight(tile_id)),
            serialize_tile=serialize_tile,
            context=context,
        )
        cached_tiles = [_cached_tile_json(result) for result in results]
        for cached_tile in cached_tiles:
            cached_tile |= tile_formats.get(cached_tile["id"], {})
        return cached_tiles

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="tile_ids",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Comma-separated dashboard tile IDs to run widgets for.",
            ),
        ],
        responses={200: RunWidgetsResponseSerializer},
    )
    @action(methods=["GET"], detail=True, required_scopes=["dashboard:read"])
    def run_widgets(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        tile_ids = parse_tile_ids(request.query_params.get("tile_ids"))
        if not tile_ids:
            raise exceptions.ValidationError("tile_ids is required.")
        if len(tile_ids) > MAX_WIDGETS_BATCH_SIZE:
            raise exceptions.ValidationError(f"At most {MAX_WIDGETS_BATCH_SIZE} tile_ids may be requested at once.")

        dashboard = self.get_object()
        user_access_control = UserAccessControl(user=cast(User, request.user), team=self.team)

        results_by_id: dict[int, dict[str, Any]] = {}
        runs: list[WidgetRun] = []

        for plan in plan_widget_runs(dashboard_id=dashboard.id, tile_ids=tile_ids):
            if isinstance(plan, WidgetRunRefusal):
                results_by_id[plan.tile_id] = _widget_run_error(plan.tile_id, plan.widget_type, plan.error)
                continue

            # The checks run in this order and stop at the first error, so a refused tile takes no throttle token.
            error = (
                widget_product_access_error(widget_type=plan.widget_type, user_access_control=user_access_control)
                or get_widget_api_scope_error(plan.required_scopes, request)
                or get_dashboard_widget_query_throttle_error(request, self)
                or get_widget_rate_limit_error(plan.widget_type, request, self)
            )
            if error:
                results_by_id[plan.tile_id] = _widget_run_error(plan.tile_id, plan.widget_type, error)
                continue

            runs.append(plan)

        if runs:
            max_workers = min(RUN_WIDGETS_QUERY_CONCURRENCY, len(runs))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                # Each worker gets a copy of the request context, so the query tags (such as the API key
                # access method that the metrics concurrency limits read) reach the widget query.
                futures = [
                    executor.submit(
                        _run_in_context,
                        contextvars.copy_context(),
                        partial(
                            run_widget,
                            team=self.team,
                            user=cast(User, request.user),
                            dashboard_id=dashboard.id,
                            run=run,
                        ),
                    )
                    for run in runs
                ]
                for future in as_completed(futures):
                    result = future.result()
                    results_by_id[result.tile_id] = {
                        "tile_id": result.tile_id,
                        "widget_type": result.widget_type,
                        "result": result.result,
                        "error": result.error,
                    }

        results = [results_by_id[tile_id] for tile_id in tile_ids]

        return Response({"results": results})

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="widget_type",
                type=str,
                enum=sorted(EXPECTED_WIDGET_TYPES),
                many=True,
                style="form",
                explode=False,
                required=False,
                description="Widget types to return. Omit to return every registered widget type.",
            ),
        ],
        responses={200: WidgetCatalogResponseSerializer},
    )
    @action(methods=["GET"], detail=False, required_scopes=["dashboard:read"])
    def widget_catalog(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """List registered dashboard widget types and per-type config_schema documentation for agents."""
        widget_types = parse_widget_type_filter(request.query_params.getlist("widget_type"))
        return Response({"results": [asdict(entry) for entry in widget_catalog(widget_types)]})

    @extend_schema(
        request=AddDashboardWidgetsBatchRequestOpenApiSerializer,
        responses={201: AddDashboardWidgetsBatchResponseSerializer},
    )
    @action(methods=["POST"], detail=True, url_path="widgets/batch", required_scopes=["dashboard:write"])
    def widgets_batch(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Add multiple widget tiles to a dashboard in one atomic request."""
        dashboard = self.get_object()
        if dashboard.deleted:
            raise exceptions.NotFound()

        serializer = AddDashboardWidgetsBatchRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        widget_payloads = cast(builtins.list[dict[str, Any]], serializer.validated_data["widgets"])

        user = cast(User, request.user)
        user_access_control = UserAccessControl(user=user, team=self.team)
        tile_context = {**self.get_serializer_context(), "dashboard": dashboard}

        tile_ids = create_widget_tiles(
            team_id=dashboard.team_id,
            dashboard_id=dashboard.id,
            user=user,
            user_access_control=user_access_control,
            tiles=[
                NewWidgetTile(
                    widget_type=payload["widget_type"],
                    config=payload["config"],
                    name=payload.get("name"),
                    description=payload.get("description", ""),
                    layouts=payload.get("layouts"),
                    show_description=payload.get("show_description"),
                )
                for payload in widget_payloads
            ],
        )
        # The tiles were just written, so read them from the writer: a replica that lags would miss them.
        tiles_by_id = {
            tile.id: tile
            for tile in DashboardTile.objects.using(router.db_for_write(DashboardTile))
            .select_related("widget", "widget__created_by", "widget__last_modified_by")
            .filter(dashboard=dashboard, id__in=tile_ids)
        }
        tiles = [tiles_by_id[tile_id] for tile_id in tile_ids]

        for tile in tiles:
            assert tile.widget is not None
            _report_dashboard_tile_added(
                user=user,
                dashboard=dashboard,
                tile_type="widget",
                widget_type=tile.widget.widget_type,
                request=request,
                tile=tile,
            )

        return Response(
            {"tiles": DashboardTileSerializer(tiles, context=tile_context, many=True).data},
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        operation_id="dashboards_update_widgets_batch",
        request=UpdateDashboardWidgetsBatchRequestOpenApiSerializer,
        responses={200: UpdateDashboardWidgetsBatchResponseSerializer},
    )
    @action(methods=["PATCH"], detail=True, url_path="widgets/batch_update", required_scopes=["dashboard:write"])
    def update_widgets_batch(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Update the settings of existing widgets in place, atomically — config, name, and description.

        Each entry targets a widget by its tile_id and reuses the same write path as the dashboard PATCH endpoint.
        The widget_type is immutable. This edits widget settings only (config, name, description); tile placement
        (layouts, show_description) is a dashboard concern — use the dashboard PATCH endpoint or reorder_tiles for
        that. All updates succeed or fail together. To add new widgets, use the widgets/batch POST endpoint; to
        remove one, use delete_tile.
        """
        dashboard = self.get_object()
        if dashboard.deleted:
            raise exceptions.NotFound()

        serializer = UpdateDashboardWidgetsBatchRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        widget_payloads = cast(builtins.list[dict[str, Any]], serializer.validated_data["widgets"])

        user = cast(User, request.user)
        user_access_control = UserAccessControl(user=user, team=self.team)

        with transaction.atomic():
            tiles = [
                self._apply_widget_tile_update(
                    dashboard=dashboard,
                    user=user,
                    user_access_control=user_access_control,
                    payload=payload,
                    request=request,
                )
                for payload in widget_payloads
            ]

        for tile in tiles:
            tile.refresh_from_db()

        # Report after the transaction commits so a rolled-back batch never emits events.
        for tile, payload in zip(tiles, widget_payloads):
            _report_dashboard_widget_updated(
                user=user,
                dashboard=dashboard,
                tile=tile,
                fields_changed=[field for field in ("config", "name", "description") if field in payload],
                request=request,
            )

        tile_context = {**self.get_serializer_context(), "dashboard": dashboard}
        return Response({"tiles": DashboardTileSerializer(tiles, context=tile_context, many=True).data})

    def _apply_widget_tile_update(
        self,
        *,
        dashboard: Dashboard,
        user: User,
        user_access_control: UserAccessControl,
        payload: dict[str, Any],
        request: Request,
    ) -> DashboardTile:
        tile = get_object_or_404(
            DashboardTile,
            id=payload["tile_id"],
            dashboard=dashboard,
            dashboard__team__project_id=self.team.project_id,
        )
        if tile.widget_id is None:
            raise exceptions.ValidationError(f"Tile {payload['tile_id']} is not a widget tile.")

        widget_data: dict[str, Any] = {
            field: payload[field] for field in ("widget_type", "config", "name", "description") if field in payload
        }
        if widget_data:
            DashboardSerializer._apply_patch_widget_update(
                widget_id=tile.widget_id,
                widget_data=widget_data,
                user=user,
                user_access_control=user_access_control,
                dashboard=dashboard,
                request=request,
            )

        return tile

    def _format_insight_for_llm(
        self, insight: Insight, insight_data: dict, insight_result: InsightResult
    ) -> str | None:
        if not settings.EE_AVAILABLE:
            return None
        try:
            from ee.hogai.context.insight.format import format_query_results_for_llm

            query_dict = insight.query
            if not query_dict:
                return None
            query = InsightVizNode.model_validate(query_dict)
            if not query.source:
                return None
            result_dict = {
                "results": insight_data.get("result"),
                "columns": insight_data.get("columns"),
                # Total-value rows carry no dates, so the formatter labels them with the ranges the query ran over.
                "resolved_date_range": insight_result.resolved_date_range,
                "resolved_compare_date_range": insight_result.resolved_compare_date_range,
            }
            return format_query_results_for_llm(query.source, result_dict, self.team)
        except Exception:
            logger.warning("dashboard_run_insights_format_failed", exc_info=True, insight_id=insight.id)
            return None

    @action(
        methods=["POST"],
        detail=False,
        parser_classes=[DashboardTemplateCreationJSONSchemaParser],
    )
    def create_from_template_json(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        template_body = request.data["template"]
        if template_body.get("customization") is not None:
            customization = DashboardCustomizationSerializer(data=template_body["customization"])
            if not customization.is_valid():
                raise serializers.ValidationError({"customization": customization.errors})
        with _customization_rejected_as_400():
            validate_template_groups(template_body.get("customization"), template_body.get("tiles"))
        dashboard = Dashboard.objects.create(
            team_id=self.team_id,
            created_by=cast(User, request.user),
            _create_in_folder=request.data.get("_create_in_folder"),  # type: ignore
        )

        try:
            creation_context = request.data.get("creation_context")
            apply_dashboard_template_json(
                team_id=self.team_id,
                dashboard_id=dashboard.id,
                template=template_body,
                user_id=cast(User, request.user).id,
                user_access_control=UserAccessControl(user=cast(User, request.user), team=self.team),
            )
            dashboard.refresh_from_db(using=router.db_for_write(Dashboard))

            raw_scope = template_body.get("scope")
            if raw_scope is None or raw_scope == "":
                template_scope_props: dict[str, str | None] = {"template_scope": None}
            else:
                template_scope_props = {"template_scope": raw_scope if isinstance(raw_scope, str) else str(raw_scope)}

            report_user_action(
                request.user,
                "dashboard created",
                {
                    **dashboard.get_analytics_metadata(),
                    "from_template": True,
                    "template_key": template_body["template_name"],
                    **template_scope_props,
                    "duplicated": False,
                    "creation_context": creation_context,
                },
                team=dashboard.team,
                request=request,
            )
        except Exception:
            dashboard.delete()
            raise

        return Response(DashboardSerializer(dashboard, context=self.get_serializer_context()).data)

    @action(methods=["POST"], detail=False)
    def create_unlisted_dashboard(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """
        Creates an unlisted dashboard from template by tag.
        Enforces uniqueness (one per tag per team).
        Returns 409 if unlisted dashboard with this tag already exists.
        """
        from django.db import transaction

        from posthog.models.team import Team

        tag = request.data.get("tag")

        if not tag:
            return Response(
                {"error": "tag is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if tag not in self.TEMPLATE_MAP:
            return Response(
                {"error": f"Unknown template tag: {tag}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            Team.objects.select_for_update().filter(id=self.team_id).first()

            # Read from the writer: a replica cannot see a dashboard that a concurrent request just
            # committed, which breaks this uniqueness check, or the row created below in this transaction.
            writer_dashboards = Dashboard.objects.using(router.db_for_write(Dashboard))
            existing = writer_dashboards.filter(
                team=self.team,
                deleted=False,
                creation_mode="unlisted",
                tagged_items__tag__name=tag,
            ).first()

            if existing:
                return Response(
                    {"error": f"Unlisted dashboard with tag '{tag}' already exists"},
                    status=status.HTTP_409_CONFLICT,
                )

            created = create_unlisted_dashboard(
                team=self.team, user=cast(User, request.user), template=self.TEMPLATE_MAP[tag]()
            )
            dashboard = writer_dashboards.get(team_id=self.team_id, pk=created.id)

            return Response(
                DashboardSerializer(dashboard, context=self.get_serializer_context()).data,
                status=status.HTTP_201_CREATED,
            )

    @extend_schema(
        responses={200: DashboardActivitySummarySerializer},
        description="Signals for judging whether a dashboard is still in use: its last logged change and "
        "recent human views in the app. Auto refreshes, API reads and subscriptions are not views.",
    )
    @action(methods=["GET"], detail=True, url_path="activity_summary", required_scopes=["dashboard:read"])
    def activity_summary(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        dashboard = self.get_object()

        last_edit = (
            ActivityLog.objects.filter(
                team_id=self.team_id,
                scope="Dashboard",
                item_id=str(dashboard.pk),
                was_impersonated=False,
                is_system=False,
            )
            .select_related("user")
            .order_by("-created_at")
            .first()
        )

        views = FileSystemViewLog.objects.filter(team_id=self.team_id, type="dashboard", ref=str(dashboard.pk))
        last_other_view = (
            views.exclude(user_id=cast(User, request.user).id).select_related("user").order_by("-viewed_at").first()
        )
        recent_viewer_count = views.filter(
            viewed_at__gte=now() - timedelta(days=ACTIVITY_SUMMARY_RECENT_VIEW_DAYS)
        ).count()

        return Response(
            DashboardActivitySummarySerializer(
                {
                    "last_edited_at": last_edit.created_at if last_edit else None,
                    "last_edited_by": last_edit.user if last_edit else None,
                    "last_edited_client": last_edit.client if last_edit else None,
                    "last_viewed_by_others_at": last_other_view.viewed_at if last_other_view else None,
                    "last_viewed_by_others_user": last_other_view.user if last_other_view else None,
                    "recent_viewer_count": recent_viewer_count,
                }
            ).data
        )

    @extend_schema(
        request=None,
        responses={
            201: DashboardSubscribeNudgeResponseSerializer,
            200: DashboardSubscribeNudgeResponseSerializer,
        },
        description="Send the requesting user an in-app notification suggesting they subscribe to this "
        "dashboard. Deduplicated server-side: at most one notification per user and dashboard, ever, "
        "so repeat calls return 200 with created=false.",
    )
    @action(methods=["POST"], detail=True, url_path="subscribe_nudge", required_scopes=["dashboard:write"])
    def subscribe_nudge(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        dashboard = self.get_object()
        user = cast(User, request.user)

        dedupe_key = f"dashboard_subscribe_nudge:{user.pk}:{dashboard.pk}"
        if not safe_cache_add(dedupe_key, "1", timeout=SUBSCRIBE_NUDGE_DEDUPE_TTL_SECONDS):
            return Response({"created": False}, status=status.HTTP_200_OK)

        # Durable backstop behind the cache sentinel: a nudge is once-ever per (user, dashboard),
        # so losing the sentinel (cache flush, eviction, Redis outage) must not let a second one
        # through. Mirrors the client's permanent notified marker.
        if has_been_dispatched(
            notification_type=NotificationType.SUBSCRIPTION_NUDGE,
            target_type=TargetType.USER,
            target_id=str(user.pk),
            resource_id=str(dashboard.pk),
        ):
            return Response({"created": False}, status=status.HTTP_200_OK)

        try:
            event = create_notification(
                NotificationData(
                    team_id=self.team_id,
                    notification_type=NotificationType.SUBSCRIPTION_NUDGE,
                    priority=Priority.NORMAL,
                    title=f"You keep coming back to {dashboard.name or 'this dashboard'}",
                    body="Get it delivered to your inbox every Monday instead of checking back.",
                    target_type=TargetType.USER,
                    target_id=str(user.pk),
                    resource_type="dashboard",
                    resource_id=str(dashboard.pk),
                    # Query params mirror SUBSCRIPTION_PREFILL_PARAMS in
                    # products/subscriptions/frontend/components/Subscriptions/subscriptionNudge.ts,
                    # which consumes them to prefill the new-subscription form.
                    source_url=f"/dashboard/{dashboard.pk}/subscriptions/new?prefill=nudge&via=notification",
                )
            )
        except Exception:
            # Release the sentinel so a transient create_notification failure doesn't burn the
            # nudge for the full dedupe window; then let the error propagate.
            safe_cache_delete(dedupe_key)
            raise
        if event is None:
            # Notifications disabled or no recipients resolved — report honestly so the caller
            # doesn't treat this as a delivered nudge, and release the sentinel so the nudge isn't
            # silently burned for 30 days once the condition clears.
            safe_cache_delete(dedupe_key)
            return Response({"created": False}, status=status.HTTP_200_OK)

        return Response({"created": True}, status=status.HTTP_201_CREATED)


class LegacyDashboardsViewSet(DashboardsViewSet):
    param_derived_from_user_current_team = "project_id"

    def get_parents_query_dict(self) -> dict[str, Any]:
        if not self.request.user.is_authenticated or "share_token" in self.request.GET:
            return {}
        return {"team__project_id": self.project_id}


class LegacyInsightViewSet(InsightViewSet):
    param_derived_from_user_current_team = "project_id"
