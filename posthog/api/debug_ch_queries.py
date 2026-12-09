import re
import json
import math
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count
from django.utils.timezone import now

from dateutil.relativedelta import relativedelta
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from loginas.utils import is_impersonated_session
from rest_framework import exceptions, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.hogql.query import execute_hogql_query

from posthog.auth import PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.preaggregation.experiment_exposures_sql import (
    DISTRIBUTED_EXPERIMENT_EXPOSURES_TABLE,
    SHARDED_EXPERIMENT_EXPOSURES_TABLE,
)
from posthog.clickhouse.preaggregation.experiment_metric_events_sql import (
    DISTRIBUTED_EXPERIMENT_METRIC_EVENTS_TABLE,
    SHARDED_EXPERIMENT_METRIC_EVENTS_TABLE,
)
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.models.team.team import Team
from posthog.permissions import APIScopePermission
from posthog.settings.base_variables import DEBUG
from posthog.settings.data_stores import CLICKHOUSE_AUX_CLUSTER, CLICKHOUSE_CLUSTER, CLICKHOUSE_DATABASE

from products.analytics_platform.backend.models import PreaggregationJob
from products.experiments.backend.facade import api as experiments_api
from products.experiments.backend.facade.enums import PrecomputeSkipReason
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import (
    BACKGROUND_WARMING_TRIGGERS as WEB_ANALYTICS_WARMING_TRIGGERS,
)

logger = logging.getLogger(__name__)


def _query_log_clusters() -> dict[str, str]:
    """The clusters whose nodes start queries, keyed by the query parameter that carries each name.

    A project that reads the native events table starts its queries on the events cluster. Only the
    node that starts a query logs it as an initial query, so the main cluster's query logs do not
    hold those queries.
    """
    clusters = {"cluster": CLICKHOUSE_CLUSTER}
    if settings.CLICKHOUSE_EVENTS_ONLINE_HOST or settings.CLICKHOUSE_EVENTS_OFFLINE_HOST:
        clusters["events_cluster"] = settings.CLICKHOUSE_EVENTS_CLUSTER
    return clusters


def _nest_subqueries(records: list[dict]) -> list[dict]:
    """Group the flat slowest-query rows into top-level reads, each carrying its precompute-build
    sub-queries under ``sub_queries``. Rows sharing an ``experiment_query_group_id`` form one group
    (rows without one are their own group, keyed by ``query_id``); the non-``precompute_build`` row is
    the parent. ``records`` must already be ordered for display (group total desc, parent first), which
    the SQL guarantees — dict insertion order is then preserved as the output order.
    """
    groups: dict[str, dict] = {}
    extra_parents: list[dict] = []
    for record in records:
        key = record["experiment_query_group_id"] or record["query_id"]
        bucket = groups.setdefault(key, {"parent": None, "children": []})
        if record["experiment_query_surface"] == "precompute_build":
            bucket["children"].append(record)
        elif bucket["parent"] is None:
            bucket["parent"] = record
        else:
            # The runner mints one group id per evaluation, so >1 top-level read per group isn't
            # expected. If it happens, keep the first as the group's parent and surface the rest
            # standalone rather than dropping them.
            logger.warning("slowest_queries: multiple top-level reads share group %s", key)
            extra_parents.append(record)

    results: list[dict] = []
    for bucket in groups.values():
        parent = bucket["parent"]
        if parent is None:
            # Sub-queries whose top-level read isn't in the window — show standalone so nothing is hidden.
            results.extend(bucket["children"])
            continue
        parent["sub_queries"] = bucket["children"]
        results.append(parent)
    results.extend(extra_parents)
    return results


def _cache_table_stats() -> list[dict]:
    """Physical footprint of the experiment preaggregation tables, from system.parts.

    Both tables are PARTITION BY toYYYYMMDD(expires_at) with TTL expires_at and
    ttl_only_drop_parts=1, so each partition id is the day the partition drops — the
    per-partition breakdown doubles as a TTL/growth timeline.
    """
    # Each sharded table's parts live on the cluster its Distributed table targets: exposures on
    # the main cluster, metric_events on the aux cluster — so system.parts must be read per cluster.
    tables = {
        SHARDED_EXPERIMENT_EXPOSURES_TABLE(): (DISTRIBUTED_EXPERIMENT_EXPOSURES_TABLE(), CLICKHOUSE_CLUSTER),
        SHARDED_EXPERIMENT_METRIC_EVENTS_TABLE(): (
            DISTRIBUTED_EXPERIMENT_METRIC_EVENTS_TABLE(),
            CLICKHOUSE_AUX_CLUSTER,
        ),
    }

    stats: dict[str, dict[str, Any]] = {
        sharded: {
            "table": base,
            "total_rows": 0,
            "bytes_on_disk": 0,
            "active_parts": 0,
            "partition_count": 0,
            "oldest_partition": None,
            "newest_partition": None,
            "partitions": [],
        }
        for sharded, (base, _) in tables.items()
    }

    for cluster in dict.fromkeys(cluster for _, cluster in tables.values()):
        cluster_tables = [sharded for sharded, (_, c) in tables.items() if c == cluster]
        # cluster() reads one replica per shard. clusterAllReplicas would visit every replica and,
        # unlike query_log (deduped via is_initial_query), each replica of a shard reports the same
        # parts — rows/bytes would be multiplied by the replica count.
        try:
            response = sync_execute(
                """
                SELECT
                    table,
                    partition,
                    sum(rows) AS rows,
                    sum(bytes_on_disk) AS bytes_on_disk,
                    count() AS parts
                FROM cluster(%(cluster)s, system, parts)
                WHERE
                    database = %(database)s
                    AND table IN %(tables)s
                    AND active
                GROUP BY table, partition
                ORDER BY table, partition
                SETTINGS skip_unavailable_shards=1
                """,
                {
                    "cluster": cluster,
                    "database": CLICKHOUSE_DATABASE,
                    "tables": cluster_tables,
                },
            )
        except Exception:
            # One cluster being unreachable (or absent in a single-cluster deployment) must not
            # take down the stats read from the healthy cluster.
            logger.exception("cache_health: failed to read system.parts from cluster %s", cluster)
            for sharded in cluster_tables:
                stats[sharded]["unavailable"] = True
            continue
        for table, partition, rows, bytes_on_disk, parts in response:
            entry = stats.get(table)
            if entry is None:
                continue
            entry["total_rows"] += rows
            entry["bytes_on_disk"] += bytes_on_disk
            entry["active_parts"] += parts
            entry["partition_count"] += 1
            entry["partitions"].append(
                {"partition": partition, "rows": rows, "bytes_on_disk": bytes_on_disk, "parts": parts}
            )
    for entry in stats.values():
        if entry["partitions"]:
            entry["oldest_partition"] = entry["partitions"][0]["partition"]
            entry["newest_partition"] = entry["partitions"][-1]["partition"]
    return list(stats.values())


# Products on the shared lazy-precompute framework, keyed by the `product` query
# param of `precompute_health`. Lazy-served reads share the framework's uniform
# `_lazy_query` tag suffix, scoped by `log_comment_product` (the product tag the
# runners set) so registered products cannot cross-contaminate each other's hit
# ratios. `warming_triggers` are the product's OWN background-warmer triggers,
# imported from the product module — deliberately not the framework-shared
# "warmingV2", which belongs to the fleet-wide generic insight cache warmer and
# would attribute every product's insight warming to this product's economics.
# `eligible_live_query_types` — live (non-precomputed) read tags whose shapes the
# product's lazy path could have served, the denominator of its hit ratio. When a
# product grows a new live strategy tag, add it here or the ratio undercounts
# that family's misses.
_PRECOMPUTE_PRODUCTS: dict[str, dict[str, Any]] = {
    "web_analytics": {
        "log_comment_product": "web_analytics",
        "warming_triggers": tuple(sorted(WEB_ANALYTICS_WARMING_TRIGGERS)),
        "eligible_live_query_types": (
            "web_overview_query",
            "web_overview_preaggregated_query",
            "web_overview_dimensional_query",
            "web_overview_no_join_query",
            "web_overview_session_id_set_query",
            "stats_table_main_query",
            "stats_table_path_bounce_query",
            "stats_table_path_bounce_and_avg_time_query",
            "stats_table_no_join_path_bounce_query",
            "stats_table_no_join_path_bounce_and_avg_time_query",
            "stats_table_session_id_set_path_bounce_query",
            "stats_table_session_id_set_path_bounce_and_avg_time_query",
            "stats_table_frustration_metrics_query",
            "stats_table_entry_bounce_query",
            "stats_table_preaggregated_query",
            "stats_table_preaggregated_path_breakdown_query",
            "stats_table_preaggregated_entry_bounce_query",
            "stats_table_dimensional_query",
            "stats_table_dimensional_path_breakdown_query",
            "stats_table_dimensional_entry_bounce_query",
            "web_goals_query",
            "web_vitals_path_breakdown_query",
        ),
    },
}

# Reads that arrive through these channels are not user-facing dashboard traffic
# (background warming, batch workflows, API scripts) and would distort the ratio.
_PRECOMPUTE_EXCLUDED_WORKLOADS = ("Workload.OFFLINE", "OFFLINE")

# One replica being down must degrade this observability endpoint to
# partial data, not take it out entirely — the endpoint exists precisely
# for incidents, which is when replicas tend to be missing.
_PRECOMPUTE_HEALTH_QUERY_SETTINGS = {"skip_unavailable_shards": 1, "max_execution_time": 90}


def _bucket_axis(hours: int) -> tuple[str, str, list[str], dict[str, int]]:
    """Zero-fillable time axis for the timeseries endpoints: hourly buckets up to 48h, daily beyond.

    Returns the ClickHouse bucketing function, the interval name, the bucket keys (ISO strings in
    explicit UTC, matching what the SQL's formatDateTime emits — so no assumption about the
    ClickHouse server timezone or driver naive/aware behavior is needed), and a key→index lookup.
    """
    bucket_fn = "toStartOfHour" if hours <= 48 else "toStartOfDay"
    bucket_delta = timedelta(hours=1) if hours <= 48 else timedelta(days=1)
    interval = "hour" if hours <= 48 else "day"

    window_start = datetime.now(UTC) - timedelta(hours=hours)
    if interval == "hour":
        first_bucket = window_start.replace(minute=0, second=0, microsecond=0)
    else:
        first_bucket = window_start.replace(hour=0, minute=0, second=0, microsecond=0)
    buckets: list[datetime] = []
    cursor = first_bucket
    end = datetime.now(UTC)
    while cursor <= end:
        buckets.append(cursor)
        cursor += bucket_delta
    bucket_keys = [b.strftime("%Y-%m-%dT%H:%M:%SZ") for b in buckets]
    index_by_bucket = {key: i for i, key in enumerate(bucket_keys)}
    return bucket_fn, interval, bucket_keys, index_by_bucket


@extend_schema(exclude=True)
class DebugCHQueries(viewsets.ViewSet):
    """
    List recent CH queries initiated by this user.
    """

    # `scope_object = "INTERNAL"` blocks a staff user's full-access (`*`) PAT via the
    # wildcard short-circuit in `APIScopePermission.has_permission`. The action below pins
    # `query_performance:read` — an OAuth-hidden, PAT-grantable scope (see
    # OAUTH_HIDDEN_SCOPE_OBJECTS) that automation carries; the browser uses session auth,
    # which bypasses scope checks. `is_staff` gates the action itself in every case.
    scope_object = "INTERNAL"
    permission_classes = [IsAuthenticated, APIScopePermission]
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication]
    required_scopes: Optional[list[str]] = None

    def _get_path(self, query: str) -> Optional[str]:
        try:
            return re.findall(r"request:([a-zA-Z0-9-_@]+)", query)[0].replace("_", "/")
        except:
            return None

    _ALLOWED_FILTER_KEYS = frozenset({"insight_id", "experiment_id"})

    def _log_comment_filter(self, filter_key: str, filter_value: str) -> str:
        """Build a WHERE clause filtering on a log_comment JSON field, scoped to one team.

        Insight and experiment ids are sequential integers, so the log_comment match on its own
        reads any team's rows — every caller binds `team_id` alongside it.
        """
        if filter_key not in self._ALLOWED_FILTER_KEYS:
            raise ValueError(f"Invalid filter_key: {filter_key!r}")
        return (
            f"JSONExtractRaw(log_comment, '{filter_key}') = %(filter_value)s"
            " AND JSONExtractInt(log_comment, 'team_id') = %(team_id)s"
        )

    def hourly_stats(self, filter_key: str, filter_value: str, team_id: int):
        params = {
            "filter_value": filter_value,
            "team_id": team_id,
            "start_time": now() - timedelta(days=14),
            "not_query": "%request:_api_debug_ch_queries_%",
            **_query_log_clusters(),
        }

        # nosemgrep: clickhouse-fstring-param-audit - filter_clause from internal _log_comment_filter
        filter_clause = self._log_comment_filter(filter_key, filter_value)
        query_log_rows = " UNION ALL ".join(
            f"""
                    SELECT query_start_time, exception, query_duration_ms
                    FROM clusterAllReplicas(%({cluster_param})s, system, query_log)
                    WHERE
                        {filter_clause} AND
                        event_time > %(start_time)s AND
                        type != 'QueryStart' AND
                        query NOT LIKE %(not_query)s AND
                        is_initial_query
                    SETTINGS skip_unavailable_shards=1
            """
            for cluster_param in _query_log_clusters()
        )
        sql_query = f"""
            SELECT
                hour,
                sum(successful_queries) AS successful_queries,
                sum(exceptions) AS exceptions,
                avg(avg_response_time_ms) AS avg_response_time_ms
            FROM (
                SELECT
                    toStartOfHour(query_start_time) AS hour,
                    countIf(exception = '') AS successful_queries,
                    countIf(exception != '') AS exceptions,
                    avg(query_duration_ms) AS avg_response_time_ms
                FROM (
                    {query_log_rows}
                )
                GROUP BY hour
                ORDER BY hour
            )
            GROUP BY hour
            ORDER BY hour
        """

        response = sync_execute(sql_query, params)
        return [
            {
                "hour": resp[0],
                "successful_queries": resp[1],
                "exceptions": resp[2],
                "avg_response_time_ms": resp[3],
            }
            for resp in response
        ]

    def stats(self, filter_key: str, filter_value: str, team_id: int):
        params = {
            "filter_value": filter_value,
            "team_id": team_id,
            "start_time": now() - timedelta(days=14),
            **_query_log_clusters(),
        }

        # nosemgrep: clickhouse-fstring-param-audit - filter_clause from internal _log_comment_filter
        filter_clause = self._log_comment_filter(filter_key, filter_value)
        query_log_rows = " UNION ALL ".join(
            f"""
                SELECT
                    query_id, query, query_start_time, exception, query_duration_ms
                FROM clusterAllReplicas(%({cluster_param})s, system, query_log)
                WHERE
                    {filter_clause} AND
                    event_time > %(start_time)s AND
                    type != 'QueryStart' AND
                    is_initial_query

                SETTINGS skip_unavailable_shards=1
            """
            for cluster_param in _query_log_clusters()
        )
        sql_query = f"""
            SELECT
                count(*) AS total_queries,
                countIf(exception != '') AS total_exceptions,
                avg(query_duration_ms) AS average_query_duration_ms,
                max(query_duration_ms) AS max_query_duration_ms,
                (countIf(exception != '') / count(*)) * 100 AS exception_percentage
            FROM (
                {query_log_rows}
            )
        """

        response = sync_execute(sql_query, params)
        return {
            "total_queries": response[0][0],
            "total_exceptions": response[0][1],
            "average_query_duration_ms": response[0][2],
            "max_query_duration_ms": response[0][3],
            "exception_percentage": response[0][4],
        }

    def queries(
        self,
        request: Request,
        team_id: Optional[int] = None,
        filter_key: Optional[str] = None,
        filter_value: Optional[str] = None,
    ):
        params: dict = {
            "not_query": "%request:_api_debug_ch_queries_%",
            # Each query cancel request searches system.processes on every node for the query to
            # kill (posthog/clickhouse/cancel.py). Those searches are not queries the user ran.
            "not_cancel_lookup": "%FROM clusterAllReplicas(%, system.processes)%",
            **_query_log_clusters(),
        }
        if filter_key and filter_value:
            # nosemgrep: clickhouse-fstring-param-audit - where_clause from internal _log_comment_filter
            where_clause = self._log_comment_filter(filter_key, filter_value)
            params["filter_value"] = filter_value
            params["team_id"] = team_id
            query_limit = 10
        else:
            where_clause = "query LIKE %(query)s AND event_time > %(start_time)s"
            params["query"] = f"/* user_id:{request.user.pk} %"
            # Keep this a datetime. A Unix timestamp float renders as a bare number, and ClickHouse
            # cannot use a number bound on event_time to skip granules, so every replica reads its
            # whole query_log.
            params["start_time"] = now() - relativedelta(minutes=10)
            query_limit = 100
        # A query writes at most two query_log rows (QueryStart and its end row), so twice as many
        # rows as queries holds the newest query_limit queries.
        params["row_limit"] = 2 * query_limit
        params["query_limit"] = query_limit

        query_log_rows = " UNION ALL ".join(
            f"""
                SELECT
                    query_id, query, query_start_time, exception, query_duration_ms, toInt8(type) AS type,
                    ProfileEvents, log_comment
                FROM clusterAllReplicas(%({cluster_param})s, system, query_log)
                WHERE
                    {where_clause} AND
                    query NOT LIKE %(not_query)s AND
                    query NOT LIKE %(not_cancel_lookup)s AND
                    is_initial_query
                ORDER BY query_start_time DESC
                LIMIT %(row_limit)s

                SETTINGS skip_unavailable_shards=1
            """
            for cluster_param in _query_log_clusters()
        )
        # nosemgrep: clickhouse-fstring-param-audit - query_log_rows holds where_clause from the internal builder
        response = sync_execute(
            f"""
            SELECT
                query_id,
                argMax(query, type) AS query,
                argMax(query_start_time, type) AS query_start_time,
                argMax(exception, type) AS exception,
                argMax(query_duration_ms, type) AS query_duration_ms,
                argMax(ProfileEvents, type) as profile_events,
                argMax(log_comment, type) AS log_comment,
                max(type) AS status
            FROM (
                {query_log_rows}
            )
            GROUP BY query_id
            ORDER BY query_start_time DESC
            LIMIT %(query_limit)s
            """,
            params,
        )
        return [
            {
                "query_id": resp[0],
                "query": resp[1],
                "timestamp": resp[2],
                "exception": resp[3],
                "execution_time": resp[4],
                "profile_events": resp[5],
                "logComment": json.loads(resp[6]) if resp[6] else {},
                "status": resp[7],
                "path": self._get_path(resp[1]),
            }
            for resp in response
        ]

    def list(self, request):
        if not (request.user.is_staff or DEBUG or is_impersonated_session(request)):
            raise exceptions.PermissionDenied("You're not allowed to see queries.")

        tag_queries(product=Product.INTERNAL, feature=Feature.DEBUG_QUERY)

        insight_id = request.query_params.get("insight_id")
        experiment_id = request.query_params.get("experiment_id")

        filter_key = None
        filter_value = None
        if insight_id:
            filter_key, filter_value = "insight_id", insight_id
        elif experiment_id:
            filter_key, filter_value = "experiment_id", experiment_id

        team_id: Optional[int] = None
        if filter_key and filter_value:
            team = request.user.team
            if team is None:
                raise exceptions.PermissionDenied("You're not allowed to see queries.")
            team_id = team.pk

        queries = self.queries(request, team_id, filter_key, filter_value)
        response = {"queries": queries}
        if filter_key and filter_value and team_id is not None:
            response["stats"] = self.stats(filter_key, filter_value, team_id)
            response["hourly_stats"] = self.hourly_stats(filter_key, filter_value, team_id)
        return Response(response)

    def _serialize_precomputation_team(
        self, team: Team, enabled: bool, arr_by_org: dict[str, int] | None = None
    ) -> dict:
        org_id = str(team.organization.id) if team.organization else None
        return {
            "team_id": team.id,
            "team_name": team.name,
            "organization_id": org_id,
            "organization_name": team.organization.name if team.organization else None,
            "organization_arr": arr_by_org.get(org_id, None) if arr_by_org and org_id else None,
            "experiment_precomputation_enabled": enabled,
        }

    @action(detail=False, methods=["GET", "POST"], url_path="precomputation_teams")
    def precomputation_teams(self, request):
        if not request.user.is_staff:
            raise exceptions.PermissionDenied("Only staff users can manage precomputation teams.")

        tag_queries(product=Product.INTERNAL, feature=Feature.DEBUG_QUERY)

        if request.method == "POST":
            return self._update_precomputation(request)

        search = request.query_params.get("search", "").strip()

        if search:
            # Search by org name — return all teams in matching orgs
            teams = list(
                Team.objects.filter(organization__name__icontains=search)
                .select_related("organization")
                .order_by("organization__name", "name")
            )
            enabled_team_ids = experiments_api.list_precomputation_enabled_team_ids([team.id for team in teams])
            org_ids = {str(t.organization.id) for t in teams if t.organization}
            arr_by_org = self._fetch_org_arr(org_ids) if org_ids else {}
            return Response(
                [self._serialize_precomputation_team(team, team.id in enabled_team_ids, arr_by_org) for team in teams]
            )

        # Default: only teams with precomputation enabled
        teams = list(
            Team.objects.filter(id__in=experiments_api.list_precomputation_enabled_team_ids())
            .select_related("organization")
            .order_by("name")
        )
        org_ids = {str(t.organization.id) for t in teams if t.organization}
        arr_by_org = self._fetch_org_arr(org_ids) if org_ids else {}
        return Response([self._serialize_precomputation_team(team, True, arr_by_org) for team in teams])

    def _update_precomputation(self, request) -> Response:
        team_id = request.data.get("team_id")
        enabled = request.data.get("experiment_precomputation_enabled")

        if team_id is None or enabled is None:
            raise exceptions.ValidationError("team_id and experiment_precomputation_enabled are required.")

        try:
            team = Team.objects.select_related("organization").get(id=int(team_id))
        except (Team.DoesNotExist, TypeError, ValueError):
            raise exceptions.NotFound(f"Team {team_id} not found.")

        experiments_api.set_precomputation_enabled(team_id=team.id, enabled=enabled)

        org_id = str(team.organization.id) if team.organization else None
        arr_by_org = self._fetch_org_arr({org_id}) if org_id else {}
        return Response(self._serialize_precomputation_team(team, enabled, arr_by_org))

    # Team ID for PostHog's own project, which has data warehouse billing tables
    _POSTHOG_INTERNAL_TEAM_ID = 2

    def _fetch_org_arr(self, org_ids: set[str]) -> dict[str, int]:
        """Fetch current confirmed ARR per organization from data warehouse billing tables.

        Uses HogQL to access data warehouse tables via the PostHog internal team.
        Returns empty dict if unavailable (e.g. local dev or missing tables).
        """
        try:
            team = Team.objects.get(id=self._POSTHOG_INTERNAL_TEAM_ID)
        except Team.DoesNotExist:
            return {}

        org_id_list = ", ".join(f"'{org_id}'" for org_id in org_ids)

        try:
            # org_ids are UUIDs from our own DB. The query reads PostHog's own internal project, where the
            # staff requester's property rules do not apply.
            # nosemgrep: hogql-fstring-param-audit, hogql-query-needs-user
            response = execute_hogql_query(
                f"""
                SELECT
                    cus.organization_id,
                    round(sum(iwa.mrr) * 12) AS current_arr
                FROM prod_postgres_invoice_with_annual AS iwa
                JOIN prod_postgres_billing_customer AS cus ON iwa.customer_id = cus.id
                WHERE
                    cus.organization_id IN ({org_id_list})
                    AND iwa.type NOT LIKE '%upcoming%'
                    AND iwa.mrr > 0
                    AND toStartOfMonth(toTimeZone(iwa.period_end, 'UTC')) = toStartOfMonth(now() - INTERVAL 1 MONTH)
                GROUP BY cus.organization_id
                """,
                team=team,
                query_type="internal_org_mrr",
            )
            return {str(row[0]): round(float(row[1])) for row in response.results or []}
        except Exception:
            logger.warning("Failed to fetch org ARR from billing tables, skipping", exc_info=True)
            return {}

    @action(detail=False, methods=["GET"], url_path="slowest_queries", required_scopes=["query_performance:read"])
    def slowest_queries(self, request):
        if not request.user.is_staff:
            raise exceptions.PermissionDenied("Only staff users can view slowest queries.")

        tag_queries(product=Product.INTERNAL, feature=Feature.DEBUG_QUERY)

        try:
            hours = int(request.query_params.get("hours", 1))
        except (TypeError, ValueError):
            raise exceptions.ValidationError("hours must be an integer.")
        hours = max(1, min(hours, 168))  # clamp to 1h–7d

        team_id_filter: Optional[int] = None
        if request.query_params.get("team_id"):
            try:
                team_id_filter = int(request.query_params["team_id"])
            except (TypeError, ValueError):
                raise exceptions.ValidationError("team_id must be an integer.")
            if team_id_filter <= 0:
                raise exceptions.ValidationError("team_id must be a positive integer.")

        experiment_id_filter: Optional[int] = None
        if request.query_params.get("experiment_id"):
            try:
                experiment_id_filter = int(request.query_params["experiment_id"])
            except (TypeError, ValueError):
                raise exceptions.ValidationError("experiment_id must be an integer.")
            if experiment_id_filter <= 0:
                raise exceptions.ValidationError("experiment_id must be a positive integer.")

        metric_type_filter = request.query_params.get("metric_type") or None
        if metric_type_filter is not None and metric_type_filter not in {
            "mean",
            "funnel",
            "ratio",
            "retention",
            "quantile",
        }:
            raise exceptions.ValidationError("metric_type must be one of: mean, funnel, ratio, retention, quantile.")

        funnel_order_type_filter = request.query_params.get("funnel_order_type") or None
        if funnel_order_type_filter is not None:
            if funnel_order_type_filter not in {"ordered", "unordered", "strict"}:
                raise exceptions.ValidationError("funnel_order_type must be one of: ordered, unordered, strict.")
            if metric_type_filter != "funnel":
                raise exceptions.ValidationError("funnel_order_type can only be used with metric_type=funnel.")

        exception_code_filter: Optional[int] = None
        if request.query_params.get("exception_code"):
            try:
                exception_code_filter = int(request.query_params["exception_code"])
            except (TypeError, ValueError):
                raise exceptions.ValidationError("exception_code must be an integer.")
            if exception_code_filter <= 0:
                raise exceptions.ValidationError("exception_code must be a positive integer.")

        params: dict = {
            "hours": hours,
            "not_query": "%request:_api_debug_ch_queries_%",
        }
        extra_filters = ""
        if team_id_filter is not None:
            extra_filters += " AND team_id = %(team_id)s"
            params["team_id"] = team_id_filter
        if experiment_id_filter is not None:
            extra_filters += " AND lc_experiment_id = %(experiment_id)s"
            params["experiment_id"] = experiment_id_filter
        # metric_type and funnel_order_type are tagged before the precompute builds run, so the build
        # sub-queries carry them too and stay grouped with their parent read under these filters.
        if metric_type_filter is not None:
            extra_filters += " AND lc_experiment_metric_type = %(metric_type)s"
            params["metric_type"] = metric_type_filter
        if funnel_order_type_filter is not None:
            extra_filters += " AND lc_experiment_funnel_order_type = %(funnel_order_type)s"
            params["funnel_order_type"] = funnel_order_type_filter

        # Filter at the group level (a group's terminal exception_code, resolved per query_id in per_query):
        # keep groups where any query — read or precompute build — hit this code, so nesting stays intact.
        having_exception_code = ""
        if exception_code_filter is not None:
            having_exception_code = "HAVING countIf(exception_code = %(exception_code)s) > 0"
            params["exception_code"] = exception_code_filter

        # Each row is one ClickHouse query. A top-level read (surface != 'precompute_build') and the
        # precompute-build INSERTs it triggered share an experiment_query_group_id (set by the runner).
        # We rank groups by total duration (build + read — the user waited for both, synchronously) and
        # return every row of the top 100 groups; Python then nests the builds under their parent read.
        # Rows with no group id (legacy / non-runner queries) fall back to a group of one via `grp`.
        # Reads query_log_archive (not system.query_log, which retains only hours): the log_comment tags
        # are typed lc_* columns there, with '' when the tag is missing.
        # nosemgrep: clickhouse-fstring-param-audit - extra_filters is built from hardcoded SQL fragments; user values flow through params
        sql_query = f"""
            WITH per_query AS (
                SELECT
                    query_id,
                    argMax(query, type) AS query,
                    argMax(query_start_time, type) AS query_start_time,
                    argMax(query_duration_ms, type) AS query_duration_ms,
                    argMax(exception, type) AS exception,
                    argMax(read_bytes, type) AS read_bytes,
                    argMax(read_rows, type) AS read_rows,
                    argMax(exception_code, type) AS exception_code,
                    argMax(memory_usage, type) AS memory_usage,
                    max(type) AS status,
                    argMax(team_id, type) AS team_id,
                    argMax(lc_query_type, type) AS query_type,
                    argMax(lc_experiment_name, type) AS experiment_name,
                    argMax(lc_experiment_metric_name, type) AS experiment_metric_name,
                    argMax(lc_experiment_execution_path, type) AS experiment_execution_path,
                    argMax(lc_experiment_metric_type, type) AS experiment_metric_type,
                    argMax(lc_experiment_funnel_order_type, type) AS experiment_funnel_order_type,
                    argMax(lc_experiment_id, type) AS experiment_id,
                    argMax(lc_experiment_exposures_path, type) AS experiment_exposures_path,
                    argMax(lc_experiment_metric_events_path, type) AS experiment_metric_events_path,
                    argMax(lc_experiment_query_surface, type) AS experiment_query_surface,
                    argMax(lc_experiment_precompute_table, type) AS experiment_precompute_table,
                    argMax(lc_experiment_query_group_id, type) AS experiment_query_group_id,
                    argMax(lc_experiment_precompute_skip_reason, type) AS experiment_precompute_skip_reason,
                    argMax(lc_experiment_scan_date_from, type) AS experiment_scan_date_from,
                    argMax(lc_experiment_scan_date_to, type) AS experiment_scan_date_to,
                    argMax(lc_precompute_window_start, type) AS precompute_window_start,
                    argMax(lc_precompute_window_end, type) AS precompute_window_end
                FROM (
                    SELECT
                        query_id, query, query_start_time, query_duration_ms, exception,
                        read_bytes, read_rows, exception_code, memory_usage,
                        toInt8(type) AS type, team_id, lc_query_type, lc_experiment_id,
                        lc_experiment_name, lc_experiment_metric_name, lc_experiment_execution_path,
                        lc_experiment_metric_type, lc_experiment_funnel_order_type, lc_experiment_exposures_path,
                        lc_experiment_metric_events_path, lc_experiment_query_surface, lc_experiment_precompute_table,
                        lc_experiment_query_group_id, lc_experiment_precompute_skip_reason,
                        lc_experiment_scan_date_from, lc_experiment_scan_date_to,
                        lc_precompute_window_start, lc_precompute_window_end
                    FROM query_log_archive
                    WHERE
                        event_date >= toDate(now() - INTERVAL %(hours)s HOUR)
                        AND event_time > now() - INTERVAL %(hours)s HOUR
                        AND lc_product = 'experiments'
                        AND is_initial_query
                        AND query NOT LIKE %(not_query)s
                        {extra_filters}
                )
                GROUP BY query_id
            ),
            grouped AS (
                SELECT *, coalesce(nullIf(experiment_query_group_id, ''), query_id) AS grp FROM per_query
            ),
            ranked AS (
                SELECT grp, sum(query_duration_ms) AS total_duration_ms
                FROM grouped
                GROUP BY grp
                {having_exception_code}
                ORDER BY total_duration_ms DESC
                LIMIT 100
            )
            SELECT
                g.query_id, g.query, g.query_start_time, g.query_duration_ms, g.exception, g.status,
                g.team_id, g.query_type, g.experiment_name, g.experiment_metric_name, g.experiment_execution_path,
                g.experiment_metric_type, g.experiment_funnel_order_type, g.experiment_id, g.experiment_exposures_path,
                g.experiment_metric_events_path, g.experiment_query_surface, g.experiment_precompute_table,
                g.experiment_query_group_id, r.total_duration_ms,
                g.read_bytes, g.read_rows, g.exception_code, g.memory_usage,
                g.experiment_precompute_skip_reason,
                g.experiment_scan_date_from, g.experiment_scan_date_to,
                g.precompute_window_start, g.precompute_window_end
            FROM grouped AS g
            INNER JOIN ranked AS r ON g.grp = r.grp
            ORDER BY
                r.total_duration_ms DESC,
                g.grp,
                g.experiment_query_surface = 'precompute_build' ASC,
                g.query_duration_ms DESC
            SETTINGS skip_unavailable_shards=1
            """

        response = sync_execute(sql_query, params)

        # Batch-fetch team and org names from Postgres
        team_ids = {row[6] for row in response if row[6]}
        teams_by_id: dict = {}
        if team_ids:
            for team in Team.objects.filter(id__in=team_ids).select_related("organization"):
                teams_by_id[team.id] = {
                    "team_name": team.name,
                    "organization_id": str(team.organization.id) if team.organization else None,
                    "organization_name": team.organization.name if team.organization else None,
                }

        # Batch-fetch current ARR per organization from billing tables
        org_ids = {t["organization_id"] for t in teams_by_id.values() if t.get("organization_id")}
        arr_by_org: dict[str, int] = {}
        if org_ids:
            arr_by_org = self._fetch_org_arr(org_ids)

        # Row indices follow the final SELECT projection above.
        def _record(row) -> dict:
            team = teams_by_id.get(row[6], {})
            return {
                "query_id": row[0],
                "query": row[1],
                "timestamp": row[2],
                "execution_time": row[3],
                "exception": row[4],
                "status": row[5],
                "team_id": row[6],
                "team_name": team.get("team_name"),
                "organization_name": team.get("organization_name"),
                "organization_arr": arr_by_org.get(team.get("organization_id", ""), None),
                "query_type": row[7],
                "experiment_name": row[8],
                "experiment_metric_name": row[9],
                "experiment_execution_path": row[10],
                "experiment_metric_type": row[11],
                "experiment_funnel_order_type": row[12] or None,
                "experiment_id": row[13] or None,
                "experiment_exposures_path": row[14],
                "experiment_metric_events_path": row[15],
                "experiment_query_surface": row[16],
                "experiment_precompute_table": row[17],
                "experiment_query_group_id": row[18],
                "total_duration_ms": row[19],
                "read_bytes": row[20],
                "read_rows": row[21],
                "exception_code": row[22],
                "memory_usage": row[23],
                "experiment_precompute_skip_reason": row[24],
                "experiment_scan_date_from": row[25],
                "experiment_scan_date_to": row[26],
                "precompute_window_start": row[27],
                "precompute_window_end": row[28],
                "sub_queries": [],
            }

        return Response(_nest_subqueries([_record(row) for row in response]))

    # Skip reasons the runner tags on reads that never attempted precompute. An empty reason on a
    # direct-scan read means precompute WAS attempted but the data wasn't ready (build failed/slow) —
    # that read paid for the build AND the full events scan, so it's the bucket to watch.
    _PRECOMPUTE_SKIP_REASONS = tuple(reason.value for reason in PrecomputeSkipReason)

    @action(detail=False, methods=["GET"], url_path="precompute_overview", required_scopes=["query_performance:read"])
    def precompute_overview(self, request):
        if not request.user.is_staff:
            raise exceptions.PermissionDenied("Only staff users can view the precompute overview.")

        tag_queries(product=Product.INTERNAL, feature=Feature.DEBUG_QUERY)

        try:
            hours = int(request.query_params.get("hours", 24))
        except (TypeError, ValueError):
            raise exceptions.ValidationError("hours must be an integer.")
        hours = max(1, min(hours, 168))  # clamp to 1h–7d

        params: dict = {
            "hours": hours,
            "not_query": "%request:_api_debug_ch_queries_%",
        }

        skip_reason_counts = ",\n".join(
            f"countIf(skip_reason = '{reason}') AS skip_{reason}" for reason in self._PRECOMPUTE_SKIP_REASONS
        )
        # One terminal query_log row per query (toInt8(type) > 1 excludes QueryStart), so plain
        # counts are per-query without the GROUP BY query_id dedup the slowest_queries endpoint needs.
        # Duration/bytes stats only cover successful reads — failed ones have truncated durations.
        # Reads query_log_archive (not system.query_log, which retains only hours): the log_comment tags
        # are typed lc_* columns there, with '' when the tag is missing.
        # nosemgrep: clickhouse-fstring-param-audit - skip_reason_counts is built from the PrecomputeSkipReason enum
        reads_sql = f"""
            SELECT
                -- Untagged rows fold into direct_scan inside the GROUP BY, so the percentiles
                -- cover the merged population. Merging groups after the fact can only sum counts,
                -- not recombine percentiles.
                coalesce(
                    nullIf(lc_experiment_exposures_path, ''),
                    nullIf(lc_experiment_execution_path, ''),
                    'direct_scan'
                ) AS exposures_path,
                count() AS reads,
                countIf(exception_code != 0) AS failed_reads,
                {skip_reason_counts},
                countIf(skip_reason = '') AS attempted,
                countIf(metric_events_path = 'precomputed') AS me_precomputed,
                countIf(metric_events_path = 'direct_scan') AS me_direct_scan,
                countIf(metric_events_path = 'not_applicable') AS me_not_applicable,
                avgIf(query_duration_ms, exception_code = 0) AS avg_duration_ms,
                quantileIf(0.5)(query_duration_ms, exception_code = 0) AS p50_duration_ms,
                quantileIf(0.9)(query_duration_ms, exception_code = 0) AS p90_duration_ms,
                avgIf(read_bytes, exception_code = 0) AS avg_read_bytes,
                sum(read_bytes) AS total_read_bytes
            FROM (
                SELECT
                    query_duration_ms, exception_code, read_bytes,
                    lc_experiment_exposures_path, lc_experiment_execution_path,
                    lc_experiment_precompute_skip_reason AS skip_reason,
                    lc_experiment_metric_events_path AS metric_events_path
                FROM query_log_archive
                WHERE
                    event_date >= toDate(now() - INTERVAL %(hours)s HOUR)
                    AND event_time > now() - INTERVAL %(hours)s HOUR
                    AND lc_product = 'experiments'
                    AND lc_experiment_query_surface = 'metric'
                    AND is_initial_query
                    AND toInt8(type) > 1
                    AND query NOT LIKE %(not_query)s
            )
            GROUP BY exposures_path
            SETTINGS skip_unavailable_shards=1
            """
        reads_response = sync_execute(reads_sql, params)

        empty_path = {
            "reads": 0,
            "failed_reads": 0,
            "attempted": 0,
            "avg_duration_ms": None,
            "p50_duration_ms": None,
            "p90_duration_ms": None,
            "avg_read_bytes": None,
            "total_read_bytes": 0,
        }
        # Must match the projection order of reads_sql.
        reads_columns = (
            "exposures_path",
            "reads",
            "failed_reads",
            *(f"skip_{reason}" for reason in self._PRECOMPUTE_SKIP_REASONS),
            "attempted",
            "me_precomputed",
            "me_direct_scan",
            "me_not_applicable",
            "avg_duration_ms",
            "p50_duration_ms",
            "p90_duration_ms",
            "avg_read_bytes",
            "total_read_bytes",
        )

        def _empty_path_entry() -> dict:
            return {**empty_path, "skip_reasons": dict.fromkeys(self._PRECOMPUTE_SKIP_REASONS, 0)}

        reads_by_path: dict[str, dict] = {
            "precomputed": _empty_path_entry(),
            "direct_scan": _empty_path_entry(),
        }
        metric_events = {"precomputed": 0, "direct_scan": 0, "not_applicable": 0}
        for raw_row in reads_response:
            row = dict(zip(reads_columns, raw_row))
            # One SQL group per path (the SQL normalizes untagged rows to direct_scan), so the
            # per-stat assignment below never overwrites another group's percentiles. An unexpected
            # path surfaces as its own key rather than being silently folded in.
            entry = reads_by_path.setdefault(row["exposures_path"], _empty_path_entry())
            entry["reads"] += row["reads"]
            entry["failed_reads"] += row["failed_reads"]
            entry["attempted"] += row["attempted"]
            entry["total_read_bytes"] += row["total_read_bytes"]
            if row["reads"] > 0:
                for stat in ("avg_duration_ms", "p50_duration_ms", "p90_duration_ms", "avg_read_bytes"):
                    # avgIf/quantileIf return nan when a path has zero successful reads. STRICT_JSON
                    # is off, so a nan would serialize as literal NaN — invalid JSON for the client.
                    value = row[stat]
                    entry[stat] = value if value is not None and math.isfinite(value) else None
            for reason in self._PRECOMPUTE_SKIP_REASONS:
                entry["skip_reasons"][reason] += row[f"skip_{reason}"]
            metric_events["precomputed"] += row["me_precomputed"]
            metric_events["direct_scan"] += row["me_direct_scan"]
            metric_events["not_applicable"] += row["me_not_applicable"]

        builds_sql = """
            SELECT
                lc_experiment_precompute_table AS build_table,
                exception_code,
                count() AS builds,
                sum(query_duration_ms) AS total_duration_ms,
                sum(read_bytes) AS total_read_bytes
            FROM query_log_archive
            WHERE
                event_date >= toDate(now() - INTERVAL %(hours)s HOUR)
                AND event_time > now() - INTERVAL %(hours)s HOUR
                AND lc_product = 'experiments'
                AND lc_experiment_query_surface = 'precompute_build'
                AND is_initial_query
                AND toInt8(type) > 1
                AND query NOT LIKE %(not_query)s
            GROUP BY build_table, exception_code
            SETTINGS skip_unavailable_shards=1
            """
        builds_response = sync_execute(builds_sql, params)

        builds: dict[str, Any] = {
            "total": 0,
            "succeeded": 0,
            "failed": 0,
            "total_duration_ms": 0,
            "total_read_bytes": 0,
            # Spend on builds that failed: pure waste (the read then falls back to a full
            # events scan on top). The number that should stay near zero.
            "failed_duration_ms": 0,
            "failed_read_bytes": 0,
            "by_table": {},
            "failures_by_code": {},
        }
        for build_table, exception_code, count, total_duration_ms, total_read_bytes in builds_response:
            table_key = build_table or "unknown"
            table_entry = builds["by_table"].setdefault(table_key, {"succeeded": 0, "failed": 0})
            builds["total"] += count
            builds["total_duration_ms"] += total_duration_ms
            builds["total_read_bytes"] += total_read_bytes
            if exception_code == 0:
                builds["succeeded"] += count
                table_entry["succeeded"] += count
            else:
                builds["failed"] += count
                table_entry["failed"] += count
                builds["failed_duration_ms"] += total_duration_ms
                builds["failed_read_bytes"] += total_read_bytes
                code_key = str(exception_code)
                builds["failures_by_code"][code_key] = builds["failures_by_code"].get(code_key, 0) + count

        window_start = now() - timedelta(hours=hours)
        job_status_counts = dict(
            PreaggregationJob.objects.filter(created_at__gte=window_start).values_list("status").annotate(n=Count("id"))
        )
        jobs = {
            "ready": job_status_counts.get(PreaggregationJob.Status.READY, 0),
            "failed": job_status_counts.get(PreaggregationJob.Status.FAILED, 0),
            "pending": job_status_counts.get(PreaggregationJob.Status.PENDING, 0),
            # Marked FAILED by a waiter because the owning executor stopped heartbeating — crashes,
            # OOM-killed pods. Invisible in query_log (the INSERT never finished), so PG is the only source.
            "stale_failed": PreaggregationJob.objects.filter(
                created_at__gte=window_start,
                status=PreaggregationJob.Status.FAILED,
                error__startswith="Job was stale",
            ).count(),
            # PENDING far past any plausible INSERT runtime: nothing will ever mark these, and they
            # block the range they cover (waiters keep waiting on them until staleness detection fires).
            "stuck_pending": PreaggregationJob.objects.filter(
                status=PreaggregationJob.Status.PENDING,
                created_at__lt=now() - timedelta(minutes=15),
            ).count(),
        }

        total_reads = sum(entry["reads"] for entry in reads_by_path.values())
        total_failed_reads = sum(entry["failed_reads"] for entry in reads_by_path.values())
        return Response(
            {
                "hours": hours,
                "reads": {
                    "total": total_reads,
                    "failed": total_failed_reads,
                    "by_exposures_path": reads_by_path,
                    "metric_events": metric_events,
                },
                "builds": builds,
                "jobs": jobs,
            }
        )

    @action(detail=False, methods=["GET"], url_path="precompute_timeseries", required_scopes=["query_performance:read"])
    def precompute_timeseries(self, request):
        """Bucketed history of the precompute overview's headline numbers, for the trend charts.

        Returns arrays aligned to `buckets` (zero-filled, so charts get a continuous axis):
        read counts by path outcome, latency and bytes per precomputed read, failed-build
        counts by exit code, and bytes wasted on failed builds. Hourly buckets up to 48h,
        daily beyond; window capped at 21 days (query_log_archive retention).
        """
        if not request.user.is_staff:
            raise exceptions.PermissionDenied("Only staff users can view the precompute timeseries.")

        tag_queries(product=Product.INTERNAL, feature=Feature.DEBUG_QUERY)

        try:
            hours = int(request.query_params.get("hours", 168))
        except (TypeError, ValueError):
            raise exceptions.ValidationError("hours must be an integer.")
        hours = max(1, min(hours, 504))  # clamp to 1h–21d

        bucket_fn, interval, bucket_keys, index_by_bucket = _bucket_axis(hours)

        params: dict = {
            "hours": hours,
            "not_query": "%request:_api_debug_ch_queries_%",
        }

        # Latency and bytes stats cover successful precomputed reads only, matching the
        # overview endpoint (failed reads have truncated durations). ifNotFinite guards the
        # empty buckets, where quantileIf/avgIf return nan and nan is not valid JSON.
        # The bytes series requires the metric-events side to be precomputed too: read_bytes
        # covers the whole metric query, so a direct events scan on the metric-events side
        # (breakdowns, CUPED, ineligible metrics) swamps the cache read by orders of magnitude.
        # Fully precomputed reads touch only the preaggregation tables, so their bytes directly
        # measure whether cache reads prune to their own jobs' rows.
        # nosemgrep: clickhouse-fstring-param-audit - bucket_fn is one of two hardcoded function names
        reads_sql = f"""
            SELECT
                formatDateTime({bucket_fn}(event_time, 'UTC'), '%%Y-%%m-%%dT%%H:%%i:%%SZ', 'UTC') AS bucket,
                count() AS reads,
                countIf(exposures_path = 'precomputed') AS precomputed_reads,
                countIf(exposures_path != 'precomputed' AND skip_reason = '') AS fallback_reads,
                ifNotFinite(
                    quantileIf(0.5)(query_duration_ms, exposures_path = 'precomputed' AND exception_code = 0), 0
                ) AS precomputed_p50_duration_ms,
                ifNotFinite(
                    quantileIf(0.9)(query_duration_ms, exposures_path = 'precomputed' AND exception_code = 0), 0
                ) AS precomputed_p90_duration_ms,
                ifNotFinite(
                    avgIf(
                        read_bytes,
                        exposures_path = 'precomputed'
                            AND metric_events_path = 'precomputed'
                            AND exception_code = 0
                    ), 0
                ) AS fully_precomputed_avg_read_bytes
            FROM (
                SELECT
                    event_time,
                    query_duration_ms,
                    read_bytes,
                    exception_code,
                    coalesce(
                        nullIf(lc_experiment_exposures_path, ''),
                        lc_experiment_execution_path
                    ) AS exposures_path,
                    lc_experiment_metric_events_path AS metric_events_path,
                    lc_experiment_precompute_skip_reason AS skip_reason
                FROM query_log_archive
                WHERE
                    event_date >= toDate(now() - INTERVAL %(hours)s HOUR)
                    AND event_time > now() - INTERVAL %(hours)s HOUR
                    AND lc_product = 'experiments'
                    AND lc_experiment_query_surface = 'metric'
                    AND is_initial_query
                    AND toInt8(type) > 1
                    AND query NOT LIKE %(not_query)s
            )
            GROUP BY bucket
            SETTINGS skip_unavailable_shards=1
            """
        # nosemgrep: clickhouse-fstring-param-audit - bucket_fn is one of two hardcoded function names
        builds_sql = f"""
            SELECT
                formatDateTime({bucket_fn}(event_time, 'UTC'), '%%Y-%%m-%%dT%%H:%%i:%%SZ', 'UTC') AS bucket,
                exception_code,
                count() AS builds,
                sum(read_bytes) AS read_bytes
            FROM query_log_archive
            WHERE
                event_date >= toDate(now() - INTERVAL %(hours)s HOUR)
                AND event_time > now() - INTERVAL %(hours)s HOUR
                AND lc_product = 'experiments'
                AND lc_experiment_query_surface = 'precompute_build'
                AND is_initial_query
                AND toInt8(type) > 1
                AND query NOT LIKE %(not_query)s
            GROUP BY bucket, exception_code
            SETTINGS skip_unavailable_shards=1
            """
        reads_response = sync_execute(reads_sql, params)
        builds_response = sync_execute(builds_sql, params)

        n = len(bucket_keys)

        reads = [0] * n
        precomputed_reads = [0] * n
        fallback_reads = [0] * n
        precomputed_p50_duration_ms = [0] * n
        precomputed_p90_duration_ms = [0] * n
        fully_precomputed_avg_read_bytes = [0] * n
        failed_build_read_bytes = [0] * n
        failed_builds_by_code: dict[str, list[int]] = {}
        for (
            bucket,
            bucket_reads,
            bucket_precomputed,
            bucket_fallback,
            bucket_p50,
            bucket_p90,
            bucket_bytes,
        ) in reads_response:
            i = index_by_bucket.get(bucket)
            if i is None:
                continue
            reads[i] = bucket_reads
            precomputed_reads[i] = bucket_precomputed
            fallback_reads[i] = bucket_fallback
            precomputed_p50_duration_ms[i] = round(bucket_p50)
            precomputed_p90_duration_ms[i] = round(bucket_p90)
            fully_precomputed_avg_read_bytes[i] = round(bucket_bytes)
        for bucket, exception_code, bucket_builds, bucket_read_bytes in builds_response:
            i = index_by_bucket.get(bucket)
            if i is None or exception_code == 0:
                continue
            failed_build_read_bytes[i] += bucket_read_bytes
            code_series = failed_builds_by_code.setdefault(str(exception_code), [0] * n)
            code_series[i] += bucket_builds

        return Response(
            {
                "hours": hours,
                "interval": interval,
                "buckets": bucket_keys,
                "reads": {
                    "total": reads,
                    "precomputed": precomputed_reads,
                    "fallback": fallback_reads,
                    "precomputed_p50_duration_ms": precomputed_p50_duration_ms,
                    "precomputed_p90_duration_ms": precomputed_p90_duration_ms,
                    "fully_precomputed_avg_read_bytes": fully_precomputed_avg_read_bytes,
                },
                "builds": {
                    "failed_by_code": failed_builds_by_code,
                    "failed_read_bytes": failed_build_read_bytes,
                },
            }
        )

    @action(detail=False, methods=["GET"], url_path="cache_health", required_scopes=["query_performance:read"])
    def cache_health(self, request):
        if not request.user.is_staff:
            raise exceptions.PermissionDenied("Only staff users can view cache health.")

        tag_queries(product=Product.INTERNAL, feature=Feature.DEBUG_QUERY)

        return Response({"tables": _cache_table_stats()})

    @extend_schema(
        description="Lazy-precompute health for a product on the shared framework: hourly hit "
        "ratio (lazy-served vs eligible live reads), warmer activity, per-family miss breakdown, "
        "and per-team warmed/missing rankings. `product` selects the vocabulary "
        "(default web_analytics). Staff only.",
        parameters=[
            OpenApiParameter(
                name="product",
                type=OpenApiTypes.STR,
                enum=sorted(_PRECOMPUTE_PRODUCTS),
                required=False,
                description="Precompute vocabulary to report on. Defaults to web_analytics.",
            ),
            OpenApiParameter(
                name="hours",
                type=OpenApiTypes.INT,
                required=False,
                description="Look-back window in hours. Clamped to 1-168 (7 days). Defaults to 24.",
            ),
            OpenApiParameter(
                name="team_id",
                type=OpenApiTypes.INT,
                required=False,
                description="Narrow every section to one team's reads. Fleet-wide when omitted.",
            ),
        ],
        responses={200: dict},
    )
    @action(detail=False, methods=["GET"], url_path="precompute_health", required_scopes=["query_performance:read"])
    def precompute_health(self, request):
        if not request.user.is_staff:
            raise exceptions.PermissionDenied("Only staff users can view precompute health.")

        tag_queries(product=Product.INTERNAL, feature=Feature.DEBUG_QUERY)

        product = request.query_params.get("product", "web_analytics")
        if product not in _PRECOMPUTE_PRODUCTS:
            raise exceptions.ValidationError(f"product must be one of: {', '.join(sorted(_PRECOMPUTE_PRODUCTS))}.")
        vocabulary = _PRECOMPUTE_PRODUCTS[product]

        try:
            hours = int(request.query_params.get("hours", 24))
        except (TypeError, ValueError):
            raise exceptions.ValidationError("hours must be an integer.")
        hours = max(1, min(hours, 168))  # clamp to 1h–7d; query_log retention bounds it anyway

        # Fleet-wide by default (the warmer is one fleet-level system); a team_id
        # narrows every section to that tenant's reads.
        team_id_filter: Optional[int] = None
        if request.query_params.get("team_id"):
            try:
                team_id_filter = int(request.query_params["team_id"])
            except (TypeError, ValueError):
                raise exceptions.ValidationError("team_id must be an integer.")
            if team_id_filter <= 0:
                raise exceptions.ValidationError("team_id must be a positive integer.")

        # Identical params yield near-identical answers within minutes, but every
        # request costs several fleet-wide query_log scans — polling automation
        # must not multiply that load onto the shared cluster.
        response_cache_key = f"precompute_health/{product}/{hours}/{team_id_filter}"
        cached_payload = cache.get(response_cache_key)
        if cached_payload is not None:
            return Response(cached_payload)

        params: dict = {
            "hours": hours,
            "cluster": CLICKHOUSE_CLUSTER,
            "eligible_live_types": vocabulary["eligible_live_query_types"],
            "warming_triggers": vocabulary["warming_triggers"],
            "log_product": vocabulary["log_comment_product"],
            "excluded_workloads": _PRECOMPUTE_EXCLUDED_WORKLOADS,
        }
        team_filter_sql = ""
        if team_id_filter is not None:
            team_filter_sql = " AND JSONExtractInt(log_comment, 'team_id') = %(team_id)s"
            params["team_id"] = team_id_filter

        # One failed scan (a timeout on a strained cluster, a memory limit) must
        # cost its own section, not 500 the whole response — this endpoint is for
        # incidents, when scans are slowest. Mirrors _cache_table_stats.
        unavailable_sections: list[str] = []

        def run_section(name: str, query: str) -> list:
            try:
                return sync_execute(query, params, settings=_PRECOMPUTE_HEALTH_QUERY_SETTINGS)
            except Exception:
                logger.exception("precompute_health: section %s failed", name)
                unavailable_sections.append(name)
                return []

        # Shared read predicate: the product's lazy-served reads (framework
        # `_lazy_query` suffix, scoped by the product tag so another registered
        # product's lazy reads cannot inflate this product's numerator) or its
        # eligible live reads. The LIKE prefilter keeps the JSON parsing off the
        # bulk of query_log rows that never carried a query_type tag.
        read_predicate = """log_comment LIKE '%%"query_type"%%'
                AND (
                    (
                        endsWith(JSONExtractString(log_comment, 'query_type'), '_lazy_query')
                        AND JSONExtractString(log_comment, 'product') = %(log_product)s
                    )
                    OR JSONExtractString(log_comment, 'query_type') IN %(eligible_live_types)s
                )"""

        # User-facing reads only: background workloads, temporal batch requests,
        # and API-key scripts would distort the ratio. Exception rows are counted
        # too — tenants whose live reads FAIL are the ones precompute would help
        # most, and dropping them hid exactly those teams from the rankings.
        user_facing_sql = """
                AND JSONExtractString(log_comment, 'workload') NOT IN %(excluded_workloads)s
                AND JSONExtractString(log_comment, 'kind') != 'temporal'
                AND JSONExtractString(log_comment, 'access_method') != 'personal_api_key'"""

        hourly_rows = run_section(
            "hourly",
            f"""
            SELECT
                toStartOfHour(event_time) AS hour,
                countIf(endsWith(JSONExtractString(log_comment, 'query_type'), '_lazy_query')) AS lazy_hits,
                countIf(JSONExtractString(log_comment, 'query_type') IN %(eligible_live_types)s) AS eligible_live,
                countIf(
                    JSONExtractString(log_comment, 'query_type') IN %(eligible_live_types)s
                    AND exception_code != 0
                ) AS live_errored
            FROM clusterAllReplicas(%(cluster)s, system.query_log)
            WHERE event_time > now() - toIntervalHour(%(hours)s)
                AND type IN ('QueryFinish', 'ExceptionWhileProcessing')
                AND is_initial_query{user_facing_sql}
                AND {read_predicate}{team_filter_sql}
            GROUP BY hour
            ORDER BY hour
            """,
        )

        warming_rows = run_section(
            "warming",
            f"""
            SELECT
                toStartOfHour(event_time) AS hour,
                count() AS queries,
                uniqExactIf(
                    JSONExtractInt(log_comment, 'team_id'), JSONExtractInt(log_comment, 'team_id') != 0
                ) AS teams,
                countIf(exception_code != 0) AS errored
            FROM clusterAllReplicas(%(cluster)s, system.query_log)
            WHERE event_time > now() - toIntervalHour(%(hours)s)
                AND type IN ('QueryFinish', 'ExceptionWhileProcessing', 'ExceptionBeforeStart')
                AND is_initial_query
                AND log_comment LIKE '%%"trigger"%%'
                AND JSONExtractString(log_comment, 'trigger') IN %(warming_triggers)s{team_filter_sql}
            GROUP BY hour
            ORDER BY hour
            """,
        )

        miss_rows = run_section(
            "miss_breakdown",
            f"""
            SELECT
                JSONExtractString(log_comment, 'query_type') AS query_type,
                count() AS misses,
                countIf(exception_code != 0) AS errored
            FROM clusterAllReplicas(%(cluster)s, system.query_log)
            WHERE event_time > now() - toIntervalHour(%(hours)s)
                AND type IN ('QueryFinish', 'ExceptionWhileProcessing')
                AND is_initial_query{user_facing_sql}
                AND log_comment LIKE '%%"query_type"%%'
                AND JSONExtractString(log_comment, 'query_type') IN %(eligible_live_types)s{team_filter_sql}
            GROUP BY query_type
            ORDER BY misses DESC
            """,
        )

        # Per-strategy execution detail for one tenant: latency percentiles, volume,
        # and error codes per query_type tag. This is the triage layer — a latency
        # finding names a team; this section says which strategy regressed and
        # whether it failed by timeout, memory, or contention. Fleet-wide it would
        # be an unbounded scan for numbers the hourly sections already summarize.
        detail_rows: list = []
        if team_id_filter is not None:
            detail_rows = run_section(
                "query_detail",
                f"""
                SELECT
                    JSONExtractString(log_comment, 'query_type') AS query_type,
                    count() AS reads,
                    round(quantile(0.5)(query_duration_ms)) AS p50_ms,
                    round(quantile(0.95)(query_duration_ms)) AS p95_ms,
                    round(quantile(0.99)(query_duration_ms)) AS p99_ms,
                    max(read_bytes) AS max_read_bytes,
                    max(memory_usage) AS max_memory_bytes,
                    countIf(exception_code != 0) AS errored,
                    arrayDistinct(groupArrayIf(exception_code, exception_code != 0)) AS error_codes
                FROM clusterAllReplicas(%(cluster)s, system.query_log)
                WHERE event_time > now() - toIntervalHour(%(hours)s)
                    AND type IN ('QueryFinish', 'ExceptionWhileProcessing', 'ExceptionBeforeStart')
                    AND is_initial_query{user_facing_sql}
                    AND {read_predicate}{team_filter_sql}
                GROUP BY query_type
                ORDER BY reads DESC
                """,
            )

        # Which tenants eat the most live (missed) reads — the scout's raw material
        # for enrollment/coverage suggestions. Redundant under a team filter.
        top_team_rows: list = []
        if team_id_filter is None:
            top_team_rows = run_section(
                "top_missing_teams",
                f"""
                SELECT
                    JSONExtractInt(log_comment, 'team_id') AS team_id,
                    count() AS misses,
                    countIf(exception_code != 0) AS errored
                FROM clusterAllReplicas(%(cluster)s, system.query_log)
                WHERE event_time > now() - toIntervalHour(%(hours)s)
                    AND type IN ('QueryFinish', 'ExceptionWhileProcessing')
                    AND is_initial_query{user_facing_sql}
                    AND log_comment LIKE '%%"query_type"%%'
                    AND JSONExtractString(log_comment, 'query_type') IN %(eligible_live_types)s
                    AND JSONExtractInt(log_comment, 'team_id') != 0
                GROUP BY team_id
                ORDER BY misses DESC
                LIMIT 25
                """,
            )

        # Warming spend per tenant — the cost side of the per-team economics the
        # miss ranking gives the benefit side of. Redundant under a team filter
        # (the hourly warming section already carries that tenant's numbers).
        top_warmed_rows: list = []
        if team_id_filter is None:
            top_warmed_rows = run_section(
                "top_warmed_teams",
                f"""
                SELECT
                    JSONExtractInt(log_comment, 'team_id') AS team_id,
                    count() AS warming_queries,
                    round(sum(query_duration_ms) / 1000, 1) AS warming_seconds,
                    countIf(exception_code != 0) AS errored
                FROM clusterAllReplicas(%(cluster)s, system.query_log)
                WHERE event_time > now() - toIntervalHour(%(hours)s)
                    AND type IN ('QueryFinish', 'ExceptionWhileProcessing', 'ExceptionBeforeStart')
                    AND is_initial_query
                    AND log_comment LIKE '%%"trigger"%%'
                    AND JSONExtractString(log_comment, 'trigger') IN %(warming_triggers)s
                    AND JSONExtractInt(log_comment, 'team_id') != 0
                GROUP BY team_id
                ORDER BY warming_seconds DESC
                LIMIT 25
                """,
            )

        # ClickHouse returns naive server-time (UTC) datetimes; stamp them and
        # zero-fill the series so a silent hour reads as an explicit zero (a dead
        # warmer is the alarm condition, not a missing bucket). A failed section
        # stays an empty list — zeros there would masquerade as data.
        window_end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        hour_keys = [window_end - timedelta(hours=offset) for offset in range(hours, -1, -1)]
        hourly_by_hour = {row[0].replace(tzinfo=UTC): row for row in hourly_rows}
        warming_by_hour = {row[0].replace(tzinfo=UTC): row for row in warming_rows}

        hourly_series = []
        if "hourly" not in unavailable_sections:
            for key in hour_keys:
                _, lazy, live, live_errored = hourly_by_hour.get(key, (key, 0, 0, 0))
                hourly_series.append(
                    {
                        "hour": key.isoformat(),
                        "lazy_hits": lazy,
                        "eligible_live": live,
                        "live_errored": live_errored,
                        "hit_ratio": round(100.0 * lazy / (lazy + live), 1) if lazy + live else None,
                    }
                )
        warming_series = []
        if "warming" not in unavailable_sections:
            warming_series = [
                {"hour": key.isoformat(), "queries": row[1], "teams": row[2], "errored": row[3]}
                for key in hour_keys
                for row in [warming_by_hour.get(key, (key, 0, 0, 0))]
            ]

        total_lazy = sum(row[1] for row in hourly_rows)
        total_live = sum(row[2] for row in hourly_rows)
        payload = {
            "product": product,
            "hours": hours,
            "team_id": team_id_filter,
            "unavailable_sections": unavailable_sections,
            "summary": {
                "lazy_hits": total_lazy,
                "eligible_live": total_live,
                "live_errored": sum(row[3] for row in hourly_rows),
                "hit_ratio": round(100.0 * total_lazy / (total_lazy + total_live), 1)
                if total_lazy + total_live
                else None,
            },
            "hourly": hourly_series,
            "warming": warming_series,
            "miss_breakdown": [
                {"query_type": query_type, "misses": misses, "errored": errored}
                for query_type, misses, errored in miss_rows
            ],
            "top_missing_teams": [
                {"team_id": team_id, "misses": misses, "errored": errored} for team_id, misses, errored in top_team_rows
            ],
            "top_warmed_teams": [
                {
                    "team_id": team_id,
                    "warming_queries": warming_queries,
                    "warming_seconds": warming_seconds,
                    "errored": errored,
                }
                for team_id, warming_queries, warming_seconds, errored in top_warmed_rows
            ],
            "query_detail": [
                {
                    "query_type": query_type,
                    "reads": reads,
                    "p50_ms": p50,
                    "p95_ms": p95,
                    "p99_ms": p99,
                    "max_read_bytes": max_read_bytes,
                    "max_memory_bytes": max_memory_bytes,
                    "errored": errored,
                    "error_codes": error_codes,
                }
                for query_type, reads, p50, p95, p99, max_read_bytes, max_memory_bytes, errored, error_codes in detail_rows
            ],
        }
        # A partial response must not be served for the cache window as if it
        # were the real state — only complete payloads are cached.
        if not unavailable_sections:
            cache.set(response_cache_key, payload, timeout=120)
        return Response(payload)

    # Keys match the experiment_precompute_table tag on build INSERTs; both are always present in
    # the response so the charts render a (zero) series even for a table with no builds in window.
    _CACHE_GROWTH_TABLES = ("exposures", "metric_events")

    @action(detail=False, methods=["GET"], url_path="cache_growth", required_scopes=["query_performance:read"])
    def cache_growth(self, request):
        """Bucketed written rows/bytes per preaggregation table, from the tagged build INSERTs in
        query_log_archive — the growth-over-time companion to cache_health's point-in-time snapshot.

        written_bytes is ClickHouse's uncompressed INSERT accounting, so it will read higher than
        the compressed bytes_on_disk in cache_health. Window capped at 21 days (archive retention).
        """
        if not request.user.is_staff:
            raise exceptions.PermissionDenied("Only staff users can view cache growth.")

        tag_queries(product=Product.INTERNAL, feature=Feature.DEBUG_QUERY)

        try:
            hours = int(request.query_params.get("hours", 336))
        except (TypeError, ValueError):
            raise exceptions.ValidationError("hours must be an integer.")
        hours = max(1, min(hours, 504))  # clamp to 1h–21d

        bucket_fn, interval, bucket_keys, index_by_bucket = _bucket_axis(hours)

        params: dict = {
            "hours": hours,
            "not_query": "%request:_api_debug_ch_queries_%",
        }
        # Failed builds are excluded: their written_rows is unreliable and their (retried) work
        # would double-count against the successful build that actually populated the table.
        # nosemgrep: clickhouse-fstring-param-audit - bucket_fn is one of two hardcoded function names
        growth_sql = f"""
            SELECT
                formatDateTime({bucket_fn}(event_time, 'UTC'), '%%Y-%%m-%%dT%%H:%%i:%%SZ', 'UTC') AS bucket,
                lc_experiment_precompute_table AS build_table,
                sum(written_rows) AS written_rows,
                sum(written_bytes) AS written_bytes
            FROM query_log_archive
            WHERE
                event_date >= toDate(now() - INTERVAL %(hours)s HOUR)
                AND event_time > now() - INTERVAL %(hours)s HOUR
                AND lc_product = 'experiments'
                AND lc_experiment_query_surface = 'precompute_build'
                AND is_initial_query
                AND toInt8(type) > 1
                AND exception_code = 0
                AND query NOT LIKE %(not_query)s
            GROUP BY bucket, build_table
            SETTINGS skip_unavailable_shards=1
            """
        response = sync_execute(growth_sql, params)

        n = len(bucket_keys)
        tables: dict[str, dict[str, list[int]]] = {
            table: {"written_rows": [0] * n, "written_bytes": [0] * n} for table in self._CACHE_GROWTH_TABLES
        }
        for bucket, build_table, written_rows, written_bytes in response:
            i = index_by_bucket.get(bucket)
            entry = tables.get(build_table)
            if i is None or entry is None:
                continue
            entry["written_rows"][i] += written_rows
            entry["written_bytes"][i] += written_bytes

        return Response(
            {
                "hours": hours,
                "interval": interval,
                "buckets": bucket_keys,
                "tables": tables,
            }
        )
