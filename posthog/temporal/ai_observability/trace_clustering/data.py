"""Data access for trace and generation clustering."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import structlog

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.models.event.new_events_schema import events_read_settings
from posthog.models.team import Team
from posthog.temporal.ai_observability.trace_clustering import constants
from posthog.temporal.ai_observability.trace_clustering.models import (
    AnalysisLevel,
    ItemBatchRunIds,
    ItemEmbeddings,
    ItemId,
    ItemSummaries,
)
from posthog.temporal.ai_observability.trace_summarization.constants import (
    AI_EVENT_TYPES,
    EMBEDDING_DOCUMENT_ID_JOB_DELIMITER,
)

from products.ai_observability.backend.summarization.models import SummarizationMode

if TYPE_CHECKING:
    from products.ai_observability.backend.facade.cluster_trends import TrendItem

logger = structlog.get_logger(__name__)

# ClickHouse max_execution_time for clustering queries (seconds).
# Default HogQL timeout is 60s which is too tight for the legacy unfiltered
# query path on high-volume teams. These run in background Temporal activities.
CLUSTERING_QUERY_MAX_EXECUTION_TIME = 120


def fetch_item_embeddings_for_clustering(
    team: Team,
    window_start: datetime,
    window_end: datetime,
    max_samples: int,
    analysis_level: AnalysisLevel = "trace",
    job_id: str | None = None,
    job_scope: str = "",
) -> tuple[list[ItemId], ItemEmbeddings, ItemBatchRunIds]:
    """Query item IDs and embeddings from document_embeddings table.

    Two paths:
    - job_id present: scope to one ClusteringJob via ``metadata.job_id``
    - no job_id: return all embeddings for the document type (legacy/unfiltered)

    Each embedding's ``document_id`` is ``{item_id}::{job_id}`` (Stage A scopes it per job so
    overlapping jobs don't collapse on the ReplacingMergeTree key — see
    EMBEDDING_DOCUMENT_ID_JOB_DELIMITER). We strip it back to the bare ``item_id`` here and dedupe,
    so a trace summarized by several jobs yields one clustering item. Pre-suffix rows carry a bare
    id and pass through unchanged.

    The ``batch_run_id`` used to pair each embedding with its summary event now lives in the
    embedding's ``metadata`` JSON (read via JSONExtractString); ``rendering`` is just the
    summary mode. Transitional fallbacks keep pre-migration rows working: the job filter also
    suffix-matches the legacy ``rendering = {team}_{ts}_{job_id}`` form, and the batch_run_id
    falls back to ``rendering`` when ``metadata.batch_run_id`` is absent. Both fallbacks can be
    dropped once the table's 3-month TTL has cycled out all pre-migration rows.
    """
    document_type = (
        constants.LLMA_GENERATION_DOCUMENT_TYPE
        if analysis_level == "generation"
        else constants.LLMA_TRACE_DOCUMENT_TYPE
    )

    if job_id:
        query = parse_select(
            """
            SELECT document_id, embedding, rendering, JSONExtractString(metadata, 'batch_run_id') AS meta_batch_run_id
            FROM raw_document_embeddings
            WHERE timestamp >= {start_dt}
                AND timestamp < {end_dt}
                AND product = {product}
                AND document_type = {document_type}
                AND length(embedding) > 0
                AND (JSONExtractString(metadata, 'job_id') = {job_id} OR endsWith(rendering, {job_id_suffix}))
                AND ({job_scope} = '' OR JSONExtractString(metadata, 'job_scope') = {job_scope})
            ORDER BY rand()
            LIMIT {max_samples}
            """
        )
    else:
        query = parse_select(
            """
            SELECT document_id, embedding, rendering, JSONExtractString(metadata, 'batch_run_id') AS meta_batch_run_id
            FROM raw_document_embeddings
            WHERE timestamp >= {start_dt}
                AND timestamp < {end_dt}
                AND product = {product}
                AND (
                    document_type = {document_type}
                    OR (document_type = {document_type_legacy} AND rendering = {rendering_legacy})
                )
                AND length(embedding) > 0
            ORDER BY rand()
            LIMIT {max_samples}
            """
        )

    placeholders: dict[str, ast.Expr] = {
        "start_dt": ast.Constant(value=window_start),
        "end_dt": ast.Constant(value=window_end),
        "product": ast.Constant(value=constants.LLMA_TRACE_PRODUCT),
        "document_type": ast.Constant(value=document_type),
        "max_samples": ast.Constant(value=max_samples),
    }

    if job_id:
        placeholders["job_id"] = ast.Constant(value=job_id)
        placeholders["job_scope"] = ast.Constant(value=job_scope)
        placeholders["job_id_suffix"] = ast.Constant(value=f"_{job_id}")
    else:
        placeholders["document_type_legacy"] = ast.Constant(value=constants.LLMA_TRACE_DOCUMENT_TYPE_LEGACY)
        placeholders["rendering_legacy"] = ast.Constant(value=constants.LLMA_TRACE_RENDERING_LEGACY)

    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.QUERY, team_id=team.id):
        result = execute_hogql_query(
            query_type="ItemEmbeddingsForClustering",
            query=query,
            placeholders=placeholders,
            team=team,
            # Background clustering scans run on the offline cluster so they don't compete with
            # user-facing traffic on the online `default` pool (this is a large embedding scan).
            workload=Workload.OFFLINE,
            settings=HogQLGlobalSettings(max_execution_time=CLUSTERING_QUERY_MAX_EXECUTION_TIME),
        )

    rows = result.results or []

    logger.info(
        "fetch_item_embeddings_for_clustering_result",
        num_rows=len(rows),
        analysis_level=analysis_level,
        job_id=job_id,
    )

    # Build all maps in single loop to ensure item_ids, embeddings_map, and batch_run_ids are aligned
    item_ids: list[ItemId] = []
    embeddings_map: ItemEmbeddings = {}
    batch_run_ids_map: ItemBatchRunIds = {}

    # `rendering` values that are NOT batch_run_ids: the current summary-mode enum plus the older
    # legacy render modes. A row whose rendering is one of these and whose metadata lacks a
    # batch_run_id contributes no pairing key, so fetch_item_summaries accepts any matching summary.
    non_batch_run_id_renderings = {
        constants.LLMA_TRACE_RENDERING_LEGACY,  # "llma_trace_detailed"
        "llma_trace_minimal",  # legacy minimal rendering
        *(mode.value for mode in SummarizationMode),  # current rendering values
    }

    for row in rows:
        # document_id is `{item_id}::{job_id}` (or a bare id for pre-suffix rows). Strip back to the
        # item id; ids contain no ":", so a single split recovers it. Dedupe so a trace summarized
        # by multiple jobs (or a bare + suffixed row in transition) yields one clustering item.
        item_id = row[0].split(EMBEDDING_DOCUMENT_ID_JOB_DELIMITER, 1)[0]
        if item_id not in embeddings_map:
            item_ids.append(item_id)
        embeddings_map[item_id] = row[1]

        # batch_run_id now lives in metadata; prefer it. Pre-migration rows carry it in
        # `rendering` instead (rendering = batch_run_id, e.g. "1_2025-12-13T..._job"), so fall
        # back to rendering when it isn't one of the known mode values.
        rendering_value = row[2]
        meta_batch_run_id = row[3]
        if meta_batch_run_id:
            batch_run_ids_map[item_id] = meta_batch_run_id
        elif rendering_value and rendering_value not in non_batch_run_id_renderings:
            batch_run_ids_map[item_id] = rendering_value

    return item_ids, embeddings_map, batch_run_ids_map


def _daily_trend_sample_sql(context: HogQLContext, source_events: tuple[str, ...]) -> str:
    events_sql, _ = prepare_and_print_ast(
        parse_select(
            "SELECT uuid, timestamp, properties.$ai_trace_id AS trace_id FROM events WHERE event IN {source_events}",
            placeholders={"source_events": ast.Tuple(exprs=[ast.Constant(value=event) for event in source_events])},
        ),
        context=context,
        dialect="clickhouse",
    )
    return f"""
        WITH eligible_embeddings AS (
            SELECT substring(document_id, 1, length(document_id) - length(%(suffix)s)) AS item_id,
                metadata, embedding, inserted_at, timestamp
            FROM distributed_posthog_document_embeddings_text_embedding_3_large_3072
            WHERE team_id = %(team)s AND product = %(product)s AND document_type = %(document_type)s
                AND timestamp >= %(start)s AND timestamp < %(cutoff)s
                AND inserted_at < %(cutoff)s AND JSONExtractString(metadata, 'job_id') = %(job)s
                AND JSONExtractString(metadata, 'job_scope') = %(scope)s AND endsWith(document_id, %(suffix)s)
                AND length(embedding) = 3072
        ), sampled_items AS (
            SELECT if(%(is_generation)s, toString(uuid), trace_id) AS item_id,
                argMin(trace_id, timestamp) AS parent_id, min(timestamp) AS started
            FROM ({events_sql})
            WHERE timestamp < %(end)s
                AND (NOT %(is_generation)s OR timestamp >= %(start)s)
                AND item_id GLOBAL IN (SELECT DISTINCT item_id FROM eligible_embeddings)
            GROUP BY item_id
            HAVING started >= %(start)s AND started < %(end)s
            ORDER BY cityHash64(item_id), item_id LIMIT %(limit)s
        )
        SELECT v.item_id, argMax(tuple(JSONExtractString(v.metadata, 'batch_run_id'), v.embedding),
                   tuple(v.inserted_at, v.timestamp)) AS prepared, items.parent_id, items.started
        FROM eligible_embeddings AS v GLOBAL INNER JOIN sampled_items AS items ON v.item_id = items.item_id
        GROUP BY v.item_id, items.parent_id, items.started
        ORDER BY cityHash64(v.item_id), v.item_id
    """


def fetch_daily_trend_sample(
    team: Team,
    job_id: str,
    job_scope: str,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    limit: int,
    analysis_level: AnalysisLevel,
) -> list["TrendItem"]:
    from posthog.clickhouse.client import sync_execute

    from products.ai_observability.backend.facade.cluster_trends import TrendItem

    is_generation = analysis_level == "generation"
    context = HogQLContext(
        team=team,
        team_id=team.id,
        database=Database.create_for_posthog_tables(team),
        modifiers=HogQLQueryModifiers(convertToProjectTimezone=False),
        enable_select_queries=True,
        limit_top_select=False,
        emit_top_level_settings=False,
        property_type_overrides={"$ai_trace_id": "String"},
    )
    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.QUERY, team_id=team.id):
        sql = _daily_trend_sample_sql(context, ("$ai_generation",) if is_generation else AI_EVENT_TYPES)
        rows = sync_execute(
            sql,
            {
                **context.values,
                "team": team.id,
                "job": job_id,
                "scope": job_scope,
                "is_generation": is_generation,
                "suffix": f"::{job_id}::{job_scope}",
                "product": constants.LLMA_TRACE_PRODUCT,
                "document_type": constants.LLMA_GENERATION_DOCUMENT_TYPE
                if analysis_level == "generation"
                else constants.LLMA_TRACE_DOCUMENT_TYPE,
                "start": start,
                "end": end,
                "cutoff": cutoff,
                "limit": limit,
            },
            team_id=team.id,
            workload=Workload.OFFLINE,
            settings={
                "max_execution_time": CLUSTERING_QUERY_MAX_EXECUTION_TIME,
                **events_read_settings(context.uses_new_events_schema()),
            },
        )
    return [
        TrendItem(
            id=item,
            embedding=vector,
            trace_id=parent or "",
            timestamp=_as_iso_timestamp(started),
            batch_run_id=batch_run_id,
        )
        for item, (batch_run_id, vector), parent, started in rows
    ]


def _as_iso_timestamp(value: object) -> str:
    """Return a ``trace_timestamp`` property value as an ISO 8601 string.

    HogQL gives a datetime only when the team's property definition for the property is typed
    DateTime. If it is not, HogQL gives the raw string, which the summarizer writes with a space
    separator. Consumers read this value as ISO 8601, so make both shapes the same. A value that
    does not parse passes through unchanged.
    """
    if isinstance(value, datetime):
        return value.isoformat()
    if not value:
        return ""
    raw = str(value)
    try:
        return datetime.fromisoformat(raw).isoformat()
    except ValueError:
        return raw


def _summary_item_filter(item_ids: list[ItemId], batch_run_ids: ItemBatchRunIds, daily_job_id: str | None) -> ast.Expr:
    by_batch: dict[str | None, list[ast.Expr]] = defaultdict(list)
    for item_id in item_ids:
        batch = batch_run_ids.get(item_id) if daily_job_id else None
        by_batch[batch].append(ast.Constant(value=item_id))

    matches: list[ast.Expr] = []
    for batch, ids in by_batch.items():
        match = parse_expr("item_id IN {ids}", {"ids": ast.Tuple(exprs=ids)})
        if batch:
            match = ast.And(exprs=[match, parse_expr("batch_run_id = {batch}", {"batch": ast.Constant(value=batch)})])
        matches.append(match)
    if daily_job_id:
        job = parse_expr("properties.$ai_clustering_job_id = {job}", {"job": ast.Constant(value=daily_job_id)})
        return ast.And(exprs=[job, ast.Or(exprs=matches)])
    return ast.Or(exprs=matches)


def fetch_item_summaries(
    team: Team,
    item_ids: list[ItemId],
    batch_run_ids: ItemBatchRunIds,
    window_start: datetime,
    window_end: datetime,
    analysis_level: AnalysisLevel = "trace",
    daily_job_id: str | None = None,
) -> ItemSummaries:
    """Fetch item summaries from $ai_trace_summary or $ai_generation_summary events using HogQL.

    Filters summaries to only return those matching the batch_run_id from the embeddings,
    ensuring we get the summary from the same summarization run as the embedding.

    Args:
        team: Team object (for HogQL team-scoped queries)
        item_ids: List of item IDs to fetch summaries for (trace_ids or generation_ids)
        batch_run_ids: Mapping of item_id -> batch_run_id from the embeddings query
        window_start: Start of time window
        window_end: End of time window
        analysis_level: "trace" or "generation" - determines which event type to query

    Returns:
        Dictionary mapping item_id -> TraceSummary (includes trace_id for navigation)
    """
    # Select event name and ID property based on analysis_level
    event_name = "$ai_generation_summary" if analysis_level == "generation" else "$ai_trace_summary"
    id_property = "$ai_generation_id" if analysis_level == "generation" else "$ai_trace_id"
    if not item_ids:
        return {}

    # Rolling runs filter legacy batches in Python and need room for duplicates.
    max_rows = len(item_ids) if daily_job_id else len(item_ids) * 5

    # Use ast.Field placeholder for the ID property so HogQL can resolve materialized columns.
    # JSONExtractString would bypass materialized column optimization.
    query = parse_select(
        """
        SELECT
            {id_prop} as item_id,
            properties.$ai_summary_title as title,
            properties.$ai_summary_flow_diagram as flow_diagram,
            properties.$ai_summary_bullets as bullets,
            properties.$ai_summary_interesting_notes as interesting_notes,
            properties.trace_timestamp as trace_timestamp,
            properties.$ai_batch_run_id as batch_run_id,
            properties.$ai_trace_id as trace_id
        FROM events
        WHERE event = {event_name}
            AND timestamp >= {start_dt}
            AND timestamp < {end_dt}
            AND {item_filter}
        """
        + ("ORDER BY timestamp DESC LIMIT 1 BY item_id " if daily_job_id else "")
        + "LIMIT {max_rows}"
    )

    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.QUERY, team_id=team.id):
        result = execute_hogql_query(
            query_type="ItemSummariesForClustering",
            query=query,
            placeholders={
                "event_name": ast.Constant(value=event_name),
                "id_prop": ast.Field(chain=["properties", id_property]),
                "start_dt": ast.Constant(value=window_start),
                "end_dt": ast.Constant(value=window_end),
                "item_filter": _summary_item_filter(item_ids, batch_run_ids, daily_job_id),
                "max_rows": ast.Constant(value=max_rows),
            },
            team=team,
            workload=Workload.OFFLINE,
            settings=HogQLGlobalSettings(max_execution_time=CLUSTERING_QUERY_MAX_EXECUTION_TIME),
        )

    rows = result.results or []
    summaries: ItemSummaries = {}
    skipped_wrong_batch = 0

    for row in rows:
        item_id = row[0]
        summary_batch_run_id = row[6]  # $ai_batch_run_id from summary event

        # Backwards compatibility: only filter if BOTH embedding and summary have batch_run_ids
        # - Old embeddings (rendering="llma_trace_detailed") won't have batch_run_id → accept any summary
        # - Old summaries won't have $ai_batch_run_id → accept them (can't verify match)
        # - New embeddings + new summaries → only accept if batch_run_ids match
        expected_batch_run_id = batch_run_ids.get(item_id)
        if expected_batch_run_id and summary_batch_run_id and expected_batch_run_id != summary_batch_run_id:
            skipped_wrong_batch += 1
            continue

        # For trace-level, trace_id is the same as item_id (fallback ok)
        # For generation-level, trace_id must come from $ai_trace_id property (no fallback)
        if analysis_level == "generation":
            trace_id = row[7]
        else:
            trace_id = row[7] if row[7] else item_id

        summaries[item_id] = {
            "title": row[1],
            "flow_diagram": row[2],
            "bullets": row[3],
            "interesting_notes": row[4],
            "trace_timestamp": _as_iso_timestamp(row[5]),
            "trace_id": trace_id,
        }

    logger.debug(
        "fetch_item_summaries_result",
        total_rows=len(rows),
        unique_item_ids=len(summaries),
        skipped_wrong_batch=skipped_wrong_batch,
    )

    return summaries


@dataclass(frozen=True)
class ItemMetrics:
    """Per-item operational metrics from AI events."""

    cost: float | None
    latency: float | None
    input_tokens: int | None
    output_tokens: int | None
    error_count: int


def fetch_item_metrics(
    team: Team,
    item_ids: list[str],
    window_start: datetime,
    window_end: datetime,
    analysis_level: AnalysisLevel = "trace",
) -> dict[str, ItemMetrics]:
    """Fetch cost, latency, tokens, and error counts for clustered items.

    For trace-level: aggregates across all AI events in each trace.
    For generation-level: fetches metrics from individual $ai_generation events.
    """
    if not item_ids:
        return {}

    is_generation = analysis_level == "generation"

    if is_generation:
        # Cast constant IDs to UUID to filter on native uuid column (avoids per-row toString)
        item_ids_tuple = ast.Tuple(exprs=[ast.Constant(value=iid) for iid in item_ids])
        query = parse_select(
            """
            SELECT
                toString(uuid) as item_id,
                toFloat(properties.$ai_total_cost_usd) as cost,
                toFloat(properties.$ai_latency) as latency,
                toInt(properties.$ai_input_tokens) as input_tokens,
                toInt(properties.$ai_output_tokens) as output_tokens,
                if(properties.$ai_is_error = 'true', 1, 0) as error_count
            FROM events
            WHERE event = '$ai_generation'
                AND timestamp >= {start_dt}
                AND timestamp < {end_dt}
                AND uuid IN {item_ids}
            LIMIT {max_rows}
            """
        )
    else:
        # Use ast.Field placeholder so HogQL resolves materialized columns for $ai_trace_id
        # (JSONExtractString would bypass materialized column optimization)
        item_ids_tuple = ast.Tuple(exprs=[ast.Constant(value=iid) for iid in item_ids])
        query = parse_select(
            """
            SELECT
                {trace_id_prop} as item_id,
                sumIf(toFloat(properties.$ai_total_cost_usd), event IN ('$ai_generation', '$ai_embedding')) as cost,
                sumIf(toFloat(properties.$ai_latency), event = '$ai_generation') as latency,
                sumIf(toInt(properties.$ai_input_tokens), event IN ('$ai_generation', '$ai_embedding')) as input_tokens,
                sumIf(toInt(properties.$ai_output_tokens), event IN ('$ai_generation', '$ai_embedding')) as output_tokens,
                countIf(properties.$ai_is_error = 'true') as error_count
            FROM events
            WHERE event IN ('$ai_generation', '$ai_embedding', '$ai_span')
                AND timestamp >= {start_dt}
                AND timestamp < {end_dt}
                AND {trace_id_prop} IN {item_ids}
            GROUP BY item_id
            LIMIT {max_rows}
            """
        )

    placeholders: dict[str, ast.Expr] = {
        "start_dt": ast.Constant(value=window_start),
        "end_dt": ast.Constant(value=window_end),
        "item_ids": item_ids_tuple,
        "max_rows": ast.Constant(value=len(item_ids)),
    }
    if not is_generation:
        placeholders["trace_id_prop"] = ast.Field(chain=["properties", "$ai_trace_id"])

    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.QUERY, team_id=team.id):
        result = execute_hogql_query(
            query_type="ClusterItemMetrics",
            query=query,
            placeholders=placeholders,
            team=team,
            workload=Workload.OFFLINE,
            settings=HogQLGlobalSettings(max_execution_time=CLUSTERING_QUERY_MAX_EXECUTION_TIME),
        )

    metrics: dict[str, ItemMetrics] = {}
    for row in result.results or []:
        item_id = row[0]
        if item_id:
            metrics[item_id] = ItemMetrics(
                cost=row[1],
                latency=row[2],
                input_tokens=row[3],
                output_tokens=row[4],
                error_count=int(row[5] or 0),
            )

    logger.info(
        "fetch_item_metrics_result",
        item_count=len(metrics),
        requested=len(item_ids),
        analysis_level=analysis_level,
    )

    return metrics
