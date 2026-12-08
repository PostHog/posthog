import uuid
from typing import Any

from django.http import Http404

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, viewsets
from rest_framework.response import Response

from posthog.api.pagination import offset_page_links
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.dataclasses import frozen

from products.warehouse_sources.backend.facade.api import visible_stat_columns_by_table
from products.warehouse_sources.backend.facade.contracts import ColumnStatisticsRow
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, WarehouseColumnStatistics

# Cap how many raw rows a single list request scans past `offset` while filling a page, so
# small reads without `table_id` cannot trigger unbounded project-wide classification work.
MAX_STATISTICS_LIST_SCAN_ROWS = 2000
MAX_STATISTICS_LIST_LIMIT = 500
DEFAULT_STATISTICS_LIST_LIMIT = 100


@frozen
class _ListPagination:
    limit: int
    offset: int


class WarehouseColumnStatisticsSerializer(serializers.ModelSerializer):
    table = serializers.UUIDField(
        source="table_id", read_only=True, help_text="ID of the data warehouse table this column belongs to."
    )
    column_name = serializers.CharField(read_only=True, help_text="Name of the column these statistics describe.")
    column_type = serializers.CharField(
        read_only=True, help_text="ClickHouse type the statistics were computed against (e.g. Int64, DateTime64)."
    )
    row_count = serializers.IntegerField(
        read_only=True, help_text="Total number of rows in the table when these statistics were computed."
    )
    null_count = serializers.IntegerField(
        read_only=True, help_text="Number of NULL values in this column, or null if the Delta log carried no count."
    )
    null_fraction = serializers.FloatField(
        read_only=True, help_text="Fraction of values that are NULL (null_count / row_count), between 0 and 1."
    )
    min_value = serializers.CharField(
        read_only=True,
        help_text=(
            "Minimum value in the column, as a string. Null when unavailable. For string columns this may be "
            "truncated by the underlying Delta statistics, so treat string bounds as approximate."
        ),
    )
    max_value = serializers.CharField(
        read_only=True, help_text="Maximum value in the column, as a string. Null when unavailable (see min_value)."
    )
    has_min_max = serializers.BooleanField(
        read_only=True,
        help_text="Whether the Delta log carried min/max statistics for this column (false for some nested/binary types).",
    )
    computed_at = serializers.DateTimeField(read_only=True, help_text="When these statistics were last computed.")
    computed_for_delta_version = serializers.IntegerField(
        read_only=True, help_text="Delta table version the statistics were computed against."
    )
    stats_basis = serializers.CharField(
        read_only=True, help_text="How the statistics were produced. Currently always 'delta_log'."
    )

    class Meta:
        model = WarehouseColumnStatistics
        fields = [
            "id",
            "table",
            "column_name",
            "column_type",
            "row_count",
            "null_count",
            "null_fraction",
            "min_value",
            "max_value",
            "has_min_max",
            "computed_at",
            "computed_for_delta_version",
            "stats_basis",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def to_representation(self, instance: WarehouseColumnStatistics) -> dict[str, Any]:
        data = super().to_representation(instance)
        masked_pairs: set[tuple[uuid.UUID, str]] = self.context.get("masked_stat_pairs") or set()
        if (instance.table_id, instance.column_name) in masked_pairs:
            data["min_value"] = None
            data["max_value"] = None
            data["has_min_max"] = False
        return data


class WarehouseColumnStatisticsViewSet(TeamAndOrgViewSetMixin, viewsets.ReadOnlyModelViewSet):
    """Read per-column data statistics (null fraction, min/max, row count) for warehouse tables.

    Statistics are computed automatically after a sync and surfaced to the AI agent so it can write
    better queries. They are system-owned and read-only here. List can be filtered to one table with
    `?table_id=<uuid>`.
    """

    # Statistics describe `DataWarehouseTable` rows, so they live under the warehouse table family — both
    # the resource-level scope and the per-object filtering below key off `warehouse_table`.
    scope_object = "warehouse_table"
    scope_object_read_actions = ["list", "retrieve"]
    # `.unscoped()` is import-safe (the fail-closed manager raises on `.all()` without team context);
    # the mixin scopes every request by team_id via the parent lookup.
    queryset = WarehouseColumnStatistics.objects.unscoped()
    serializer_class = WarehouseColumnStatisticsSerializer
    ordering = "column_name"

    def _list_limit_and_offset(self, request: Any) -> _ListPagination:
        paginator = self.paginator
        limit = DEFAULT_STATISTICS_LIST_LIMIT
        offset = 0
        if paginator is not None:
            raw_limit = paginator.get_limit(request) if hasattr(paginator, "get_limit") else None
            if isinstance(raw_limit, int) and raw_limit > 0:
                limit = min(raw_limit, MAX_STATISTICS_LIST_LIMIT)
            raw_offset = paginator.get_offset(request) if hasattr(paginator, "get_offset") else 0
            if isinstance(raw_offset, int) and raw_offset > 0:
                offset = raw_offset
        return _ListPagination(limit=limit, offset=offset)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="table_id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Only return statistics for this data warehouse table.",
            )
        ]
    )
    def list(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        queryset = self.filter_queryset(self.get_queryset())
        pagination = self._list_limit_and_offset(request)
        limit = pagination.limit
        offset = pagination.offset
        batch_size = min(max(limit * 2, 100), MAX_STATISTICS_LIST_LIMIT)
        max_scan = offset + MAX_STATISTICS_LIST_SCAN_ROWS

        visible_rows: list[WarehouseColumnStatistics] = []
        masked_pairs: set[tuple[uuid.UUID, str]] = set()
        scan_offset = 0
        exhausted = False
        while len(visible_rows) <= offset + limit and scan_offset < max_scan:
            chunk = list(queryset[scan_offset : scan_offset + batch_size])
            if not chunk:
                exhausted = True
                break
            visibility = visible_stat_columns_by_table(
                self.team_id,
                [
                    ColumnStatisticsRow(
                        table_id=row.table_id,
                        column_name=row.column_name,
                        computed_at=row.computed_at,
                        full_scan_at=row.full_scan_at,
                    )
                    for row in chunk
                ],
            )
            masked_pairs.update(visibility.masked_pairs)
            for row in chunk:
                if (row.table_id, row.column_name) not in visibility.excluded_pairs:
                    visible_rows.append(row)
            scan_offset += len(chunk)
            if len(chunk) < batch_size:
                exhausted = True
                break

        page = visible_rows[offset : offset + limit]
        has_more = len(visible_rows) > offset + limit or not exhausted
        self._masked_stat_pairs: set[tuple[uuid.UUID, str]] = masked_pairs
        serializer = self.get_serializer(page, many=True)
        links = offset_page_links(request, offset=offset, limit=limit, next_offset=offset + limit if has_more else None)
        return Response(
            {
                "count": len(visible_rows) if not has_more else offset + limit + 1,
                "next": links["next"],
                "previous": links["previous"],
                "results": serializer.data,
            }
        )

    def retrieve(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        # Resolve the single requested row before classification so detail reads never scan the project.
        instance = self.get_object()
        visibility = visible_stat_columns_by_table(
            self.team_id,
            [
                ColumnStatisticsRow(
                    table_id=instance.table_id,
                    column_name=instance.column_name,
                    computed_at=instance.computed_at,
                    full_scan_at=instance.full_scan_at,
                )
            ],
        )
        if (instance.table_id, instance.column_name) in visibility.excluded_pairs:
            raise Http404
        self._masked_stat_pairs = visibility.masked_pairs
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def safely_get_queryset(self, queryset: Any) -> Any:
        # Statistics inherit their table's access: only expose those whose table the user can reach.
        # Applied for every action so retrieve on stats for an inaccessible table 404s through the
        # queryset rather than slipping past object-level checks.
        accessible_tables = self.user_access_control.filter_queryset_by_access_level(
            DataWarehouseTable.objects.filter(team_id=self.team_id)
        )
        queryset = queryset.filter(table__in=accessible_tables)
        table_id = self.request.query_params.get("table_id")
        if table_id:
            # Guard the UUID cast: a malformed table_id would otherwise raise ValueError deep in the ORM
            # and surface as a 500. Treat an unparseable id as "no such table" (empty result).
            try:
                uuid.UUID(table_id)
            except ValueError:
                return queryset.none()
            queryset = queryset.filter(table_id=table_id)
        return queryset.order_by(self.ordering, "id")

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        context["masked_stat_pairs"] = getattr(self, "_masked_stat_pairs", set())
        return context
