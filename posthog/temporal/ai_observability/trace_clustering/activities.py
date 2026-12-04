"""Temporal activities for trace clustering workflow.

This module contains the 3 activities that make up the clustering pipeline:
1. perform_clustering_compute_activity - fetch embeddings, cluster, compute distances
2. generate_cluster_labels_activity - LLM labeling for clusters
3. emit_cluster_events_activity - emit results to ClickHouse
"""

import random
import asyncio
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID

from django.utils.dateparse import parse_datetime

import numpy as np
import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.exceptions import ClickHouseAtCapacity
from posthog.models.team import Team
from posthog.temporal.ai_observability.generated_event_usage import create_generated_ai_event
from posthog.temporal.ai_observability.retries import is_last_attempt
from posthog.temporal.ai_observability.trace_clustering import constants
from posthog.temporal.ai_observability.trace_clustering.clustering import (
    calculate_distances_to_cluster_means,
    calculate_trace_distances,
    compute_2d_coordinates,
    perform_hdbscan_clustering,
    perform_kmeans_with_optimal_k,
    reduce_dimensions_for_clustering,
    reduce_dimensions_pca,
)
from posthog.temporal.ai_observability.trace_clustering.data import (
    fetch_daily_trend_sample,
    fetch_item_embeddings_for_clustering,
    fetch_item_summaries,
)
from posthog.temporal.ai_observability.trace_clustering.event_emission import emit_cluster_events
from posthog.temporal.ai_observability.trace_clustering.labeling import generate_cluster_labels, label_daily_clusters
from posthog.temporal.ai_observability.trace_clustering.models import (
    ClusteringActivityInputs,
    ClusteringComputeResult,
    ClusteringMetrics,
    ClusteringResult,
    ClusteringWorkflowInputs,
    ClusterItem,
    EmitEventsActivityInputs,
    GenerateLabelsActivityInputs,
    GenerateLabelsActivityOutputs,
    TraceSummary,
)
from posthog.temporal.common.errors import NonReportableApplicationError
from posthog.temporal.common.heartbeat import Heartbeater

from products.ai_observability.backend.facade.clustering_runtime import (
    PLAN_CLUSTER_TRENDS,
    RUN_CLUSTER_TREND_DAY,
    require_current_job,
)

logger = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from products.ai_observability.backend.facade.cluster_trends import DailyGroup, TrendItem


@activity.defn(name=PLAN_CLUSTER_TRENDS)
async def plan_cluster_trends_activity(as_of: str) -> list[ClusteringWorkflowInputs]:
    from products.ai_observability.backend.facade.cluster_trends import plan_trend_days

    targets = await asyncio.to_thread(plan_trend_days, as_of)
    return [
        ClusteringWorkflowInputs(
            team_id=target.team_id,
            job_id=target.job_id,
            analysis_level=target.analysis_level,
            trend_day=target.day.isoformat(),
            event_filters=target.event_filters,
        )
        for target in targets
    ]


def _prepare_daily_groups(sample: list["TrendItem"], dimensions: int) -> list["DailyGroup"]:
    from products.ai_observability.backend.facade.cluster_trends import describe_groups

    if len(sample) < constants.MIN_TRACES_FOR_CLUSTERING:
        return []
    normalized = np.array([item.embedding for item in sample], dtype=np.float64)
    norms = np.linalg.norm(normalized, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or np.any(norms == 0):
        raise ValueError("Invalid cluster sample embedding")
    normalized /= norms
    reduced, _ = reduce_dimensions_for_clustering(
        normalized,
        n_components=dimensions,
        n_neighbors=constants.DEFAULT_UMAP_N_NEIGHBORS,
        min_dist=constants.DEFAULT_UMAP_MIN_DIST,
    )
    labels = perform_hdbscan_clustering(
        reduced,
        min_cluster_size_fraction=constants.DEFAULT_MIN_CLUSTER_SIZE_FRACTION,
        min_samples=constants.DEFAULT_HDBSCAN_MIN_SAMPLES,
    ).labels
    return describe_groups([item.id for item in sample], normalized, np.asarray(labels))


def _process_cluster_trend_day(inputs: ClusteringWorkflowInputs) -> ClusteringResult:
    from products.ai_observability.backend.facade.cluster_trends import TrendDayConflict, TrendTarget, process_trend_day

    if not inputs.trend_day or inputs.analysis_level not in ("trace", "generation") or not inputs.job_id:
        raise ApplicationError("Cluster trends require a trace or generation job and a day", non_retryable=True)
    target = TrendTarget(
        team_id=inputs.team_id,
        job_id=inputs.job_id,
        day=date.fromisoformat(inputs.trend_day),
        event_filters=inputs.event_filters,
        analysis_level=inputs.analysis_level,
    )

    def prepare(
        team: Team, scope: str, start: datetime, end: datetime, cutoff: datetime
    ) -> tuple[list["TrendItem"], list["DailyGroup"]]:
        sample = fetch_daily_trend_sample(
            team, target.job_id, scope, start, end, cutoff, constants.DEFAULT_MAX_SAMPLES, target.analysis_level
        )
        return sample, _prepare_daily_groups(sample, inputs.dimensionality_reduction_ndims)

    def label(
        team: Team,
        clusters: list[dict[str, Any]],
        batch_run_ids: dict[str, str],
        start: datetime,
        cutoff: datetime,
        run_id: str,
    ) -> dict[int, dict[str, str]]:
        return label_daily_clusters(
            team, clusters, batch_run_ids, start, cutoff, target.analysis_level, run_id, target.job_id
        )

    def deliver(team: Team, event_id: UUID, timestamp: datetime, properties: dict[str, Any]) -> None:
        create_generated_ai_event(
            event_uuid=event_id,
            event=f"$ai_{target.analysis_level}_trend_day",
            team=team,
            distinct_id=f"cluster_trends_{target.team_id}",
            timestamp=timestamp,
            properties=properties,
            require_delivery=True,
        )

    try:
        result = process_trend_day(target, prepare, label, deliver)
    except TrendDayConflict as error:
        raise ApplicationError(str(error), non_retryable=True) from error
    return ClusteringResult(
        clustering_run_id=str(result.id),
        team_id=target.team_id,
        timestamp=result.created_at.isoformat(),
        window_start=result.start.isoformat(),
        window_end=result.end.isoformat(),
        clusters=[],
        metrics=ClusteringMetrics(total_items_analyzed=result.sampled, num_clusters=result.groups),
    )


@activity.defn(name=RUN_CLUSTER_TREND_DAY)
async def run_cluster_trend_day_activity(inputs: ClusteringWorkflowInputs) -> ClusteringResult:
    async with Heartbeater():
        return await asyncio.to_thread(_process_cluster_trend_day, inputs)


def _perform_clustering_compute(inputs: ClusteringActivityInputs) -> ClusteringComputeResult:
    """CPU-bound compute: fetch embeddings, optionally reduce dimensions, cluster with HDBSCAN.

    Pipeline:
    1. Fetch embeddings from ClickHouse
    2. UMAP dimensionality reduction (3072 -> 15 dims) - skipped if skip_umap_reduction=True
    3. HDBSCAN clustering (auto-determines k, identifies outliers)
    4. Compute distances and select representatives
    5. UMAP to 2D for visualization
    """
    window_start = parse_datetime(inputs.window_start)
    window_end = parse_datetime(inputs.window_end)
    if window_start is None or window_end is None:
        raise ValueError(f"Invalid datetime format: window_start={inputs.window_start}, window_end={inputs.window_end}")

    # Generate run_id with analysis_level for uniqueness and optional job/label suffixes
    base_run_id = f"{inputs.team_id}_{inputs.analysis_level}_{window_end.strftime('%Y%m%d_%H%M%S')}"
    if inputs.job_id:
        base_run_id = f"{base_run_id}_{inputs.job_id}"
    clustering_run_id = f"{base_run_id}_{inputs.run_label}" if inputs.run_label else base_run_id

    # The coordinator can run a team after it is deleted, so skip the run instead of failing it.
    try:
        team = Team.objects.get(
            id=inputs.team_id, clustering_config__enabled=True, organization__is_ai_data_processing_approved=True
        )
    except Team.DoesNotExist:
        logger.info("Team not eligible for clustering, skipping run", team_id=inputs.team_id)
        return ClusteringComputeResult(
            clustering_run_id=clustering_run_id,
            items=[],
            labels=[],
            centroids=[],
            distances=[],
            coords_2d=[],
            centroid_coords_2d=[],
            probabilities=[],
            analysis_level=inputs.analysis_level,
        )

    job_scope = require_current_job(inputs.team_id, inputs.job_id, inputs.job_scope)
    item_ids, embeddings_map, batch_run_ids_map = fetch_item_embeddings_for_clustering(
        team=team,
        window_start=window_start,
        window_end=window_end,
        max_samples=inputs.max_samples,
        analysis_level=inputs.analysis_level,
        job_id=inputs.job_id if inputs.job_id else None,
        job_scope=job_scope,
    )

    logger.info(
        "perform_clustering_compute_fetched_embeddings",
        num_items=len(item_ids),
        analysis_level=inputs.analysis_level,
    )

    # UMAP and HDBSCAN still need a small number of samples to produce a usable projection.
    min_traces = constants.MIN_TRACES_FOR_CLUSTERING
    if len(item_ids) < min_traces:
        logger.warning(
            "Not enough items for clustering",
            item_count=len(item_ids),
            min_required=min_traces,
            team_id=inputs.team_id,
            analysis_level=inputs.analysis_level,
        )
        return ClusteringComputeResult(
            clustering_run_id=clustering_run_id,
            items=[],
            labels=[],
            centroids=[],
            distances=[],
            coords_2d=[],
            centroid_coords_2d=[],
            probabilities=[],
            analysis_level=inputs.analysis_level,
            num_noise_points=0,
            batch_run_ids={},
        )

    # Fetch summaries to get parent trace_id for generation-level clustering
    summaries = fetch_item_summaries(
        team=team,
        item_ids=item_ids,
        batch_run_ids=batch_run_ids_map,
        window_start=window_start,
        window_end=window_end,
        analysis_level=inputs.analysis_level,
    )

    # Build ClusterItem list with explicit trace_id and generation_id
    # For generation-level, skip items without trace_id in summary to avoid invalid data
    items: list[ClusterItem] = []
    filtered_embeddings: list[list[float]] = []
    skipped_missing_trace_id = 0

    for item_id in item_ids:
        summary: TraceSummary | dict[str, str] = summaries.get(item_id, {})
        if inputs.analysis_level == "generation":
            # For generation-level: item_id is generation_id, trace_id comes from summary
            trace_id = summary.get("trace_id")
            if not trace_id:
                skipped_missing_trace_id += 1
                continue
            items.append(ClusterItem(trace_id=trace_id, generation_id=item_id))
        else:
            # For trace-level: item_id is trace_id, no generation_id
            items.append(ClusterItem(trace_id=item_id, generation_id=None))
        filtered_embeddings.append(embeddings_map[item_id])

    if skipped_missing_trace_id > 0:
        logger.warning(
            "Skipped generations missing trace_id",
            skipped_count=skipped_missing_trace_id,
            team_id=inputs.team_id,
        )

    if not items:
        logger.warning(
            "All items filtered out after summary join",
            team_id=inputs.team_id,
            analysis_level=inputs.analysis_level,
            original_item_count=len(item_ids),
        )
        return ClusteringComputeResult(
            clustering_run_id=clustering_run_id,
            items=[],
            labels=[],
            centroids=[],
            distances=[],
            coords_2d=[],
            centroid_coords_2d=[],
            probabilities=[],
            analysis_level=inputs.analysis_level,
            num_noise_points=0,
            batch_run_ids={},
        )

    embeddings_array = np.array(filtered_embeddings)

    # Step 0: Optionally L2 normalize embeddings
    if inputs.embedding_normalization == "l2":
        # L2 normalize each embedding vector (row-wise normalization)
        norms = np.linalg.norm(embeddings_array, axis=1, keepdims=True)
        # Avoid division by zero for zero vectors
        norms = np.where(norms == 0, 1, norms)
        embeddings_array = embeddings_array / norms

    # Step 1: Optionally reduce dimensions for clustering
    if inputs.dimensionality_reduction_method == "none":
        # Run HDBSCAN directly on raw embeddings (3072 dims or normalized)
        clustering_embeddings = embeddings_array
    elif inputs.dimensionality_reduction_method == "pca":
        clustering_embeddings, _ = reduce_dimensions_pca(
            embeddings_array,
            n_components=inputs.dimensionality_reduction_ndims,
        )
    else:
        # Default to UMAP
        clustering_embeddings, _ = reduce_dimensions_for_clustering(
            embeddings_array,
            n_components=inputs.dimensionality_reduction_ndims,
            n_neighbors=constants.DEFAULT_UMAP_N_NEIGHBORS,
            min_dist=constants.DEFAULT_UMAP_MIN_DIST,
        )

    # Step 2: Perform clustering based on method
    clustering_params = inputs.clustering_method_params or {}

    if inputs.clustering_method == "kmeans":
        # K-means with optimal k selection via silhouette score
        min_k = clustering_params.get("min_k", inputs.min_k)
        max_k = clustering_params.get("max_k", inputs.max_k)
        kmeans_result = perform_kmeans_with_optimal_k(
            clustering_embeddings,
            min_k=min_k,
            max_k=max_k,
        )
        labels_array = np.array(kmeans_result.labels)
        centroids_array = np.array(kmeans_result.centroids)
        # K-means doesn't have probabilities or noise
        probabilities = [1.0] * len(labels_array)
        num_noise_points = 0
        labels_list = kmeans_result.labels
        centroids_list = kmeans_result.centroids

        # Step 3: Compute distance matrix
        distances_matrix = calculate_trace_distances(clustering_embeddings, centroids_array)
    else:
        # Default to HDBSCAN
        min_cluster_size_fraction = clustering_params.get(
            "min_cluster_size_fraction", constants.DEFAULT_MIN_CLUSTER_SIZE_FRACTION
        )
        min_samples = clustering_params.get("min_samples", constants.DEFAULT_HDBSCAN_MIN_SAMPLES)
        hdbscan_result = perform_hdbscan_clustering(
            clustering_embeddings,
            min_cluster_size_fraction=min_cluster_size_fraction,
            min_samples=min_samples,
        )
        labels_array = np.array(hdbscan_result.labels)
        centroids_array = (
            np.array(hdbscan_result.centroids)
            if hdbscan_result.centroids
            else np.zeros((0, clustering_embeddings.shape[1]))
        )
        probabilities = hdbscan_result.probabilities
        num_noise_points = hdbscan_result.num_noise_points
        labels_list = hdbscan_result.labels
        centroids_list = hdbscan_result.centroids

        # Step 3: Compute distance matrix (in clustering space)
        distances_matrix = calculate_distances_to_cluster_means(
            clustering_embeddings,
            labels_array,
            centroids_array,
        )

    # Step 4: Compute 2D coordinates for visualization
    # Use the same embeddings that went into clustering so the scatter plot accurately represents the clustering space
    coords_2d, centroid_coords_2d = compute_2d_coordinates(
        clustering_embeddings,
        centroids_array,
        method=cast(Literal["umap", "pca", "tsne"], inputs.visualization_method),
    )

    return ClusteringComputeResult(
        clustering_run_id=clustering_run_id,
        items=items,
        labels=labels_list,
        centroids=centroids_list,
        distances=distances_matrix.tolist(),
        coords_2d=coords_2d.tolist(),
        centroid_coords_2d=centroid_coords_2d.tolist(),
        probabilities=probabilities,
        analysis_level=inputs.analysis_level,
        num_noise_points=num_noise_points,
        batch_run_ids=batch_run_ids_map,
    )


@activity.defn
async def perform_clustering_compute_activity(inputs: ClusteringActivityInputs) -> ClusteringComputeResult:
    """Activity 1: CPU-bound compute - fetch embeddings, cluster, compute distances.

    This activity handles all the compute-intensive work:
    - Fetches embeddings from ClickHouse
    - Performs clustering (HDBSCAN or k-means)
    - Calculates distances from each trace to all centroids
    - Computes 2D coordinates for visualization

    Output is ~150 KB (labels, centroids, distances, coords).
    Embeddings (~3-4 MB) are not passed to subsequent activities.
    """
    async with Heartbeater():
        try:
            return await asyncio.to_thread(_perform_clustering_compute, inputs)
        except (ClickHouseAtCapacity, ConcurrencyLimitExceeded) as e:
            # ClickHouse is saturated, or our own limiter holds no free slot for the query. Retrying
            # immediately would only add load, so back off with jitter to give the pool room to recover.
            backoff = random.uniform(
                constants.QUERY_CAPACITY_BACKOFF_MIN.total_seconds(),
                constants.QUERY_CAPACITY_BACKOFF_MAX.total_seconds(),
            )
            logger.warning(
                "clustering_compute_query_capacity_exhausted",
                team_id=inputs.team_id,
                analysis_level=inputs.analysis_level,
                error_type=type(e).__name__,
                backoff_seconds=round(backoff, 1),
            )
            # The retry usually gets through, so only a saturation that outlasts every attempt reaches error tracking.
            next_retry_delay = timedelta(seconds=backoff)
            error_class = (
                ApplicationError
                if is_last_attempt(next_retry_delay=next_retry_delay)
                else NonReportableApplicationError
            )
            raise error_class(
                "No ClickHouse query capacity while fetching embeddings for clustering",
                type=type(e).__name__,
                next_retry_delay=next_retry_delay,
            ) from e


def _generate_cluster_labels(inputs: GenerateLabelsActivityInputs) -> GenerateLabelsActivityOutputs:
    require_current_job(inputs.team_id, inputs.clustering_job_id, inputs.job_scope)
    """LLM labeling implementation called by the activity.

    Uses a LangGraph agent that can iteratively explore cluster structure
    and generate high-quality, distinctive labels.
    """
    window_start = parse_datetime(inputs.window_start)
    window_end = parse_datetime(inputs.window_end)
    if window_start is None or window_end is None:
        raise ValueError(f"Invalid datetime format: window_start={inputs.window_start}, window_end={inputs.window_end}")

    team = Team.objects.get(id=inputs.team_id)

    cluster_labels = generate_cluster_labels(
        team=team,
        items=inputs.items,
        labels=inputs.labels,
        item_metadata=inputs.item_metadata,
        centroid_coords_2d=inputs.centroid_coords_2d,
        window_start=window_start,
        window_end=window_end,
        batch_run_ids=inputs.batch_run_ids,
        analysis_level=inputs.analysis_level,
        trace_id=inputs.trace_id,
        session_id=inputs.session_id,
        clustering_run_id=inputs.clustering_run_id,
        clustering_job_id=inputs.clustering_job_id,
    )

    return GenerateLabelsActivityOutputs(cluster_labels=cluster_labels)


@activity.defn
async def generate_cluster_labels_activity(inputs: GenerateLabelsActivityInputs) -> GenerateLabelsActivityOutputs:
    """Activity 2: LLM labeling - generate titles and descriptions for clusters.

    This activity runs a LangGraph agent that iteratively explores cluster
    structure using tools to sample traces and generate high-quality,
    distinctive labels.

    Timeout: 10 minutes for full agent run
    Input: ~250 KB (trace IDs, cluster data, coordinates)
    Output: ~4 KB (cluster labels)
    """
    async with Heartbeater():
        return await asyncio.to_thread(_generate_cluster_labels, inputs)


def _emit_cluster_events(inputs: EmitEventsActivityInputs) -> ClusteringResult:
    require_current_job(inputs.team_id, inputs.job_id, inputs.job_scope)
    """Event emission implementation called by the activity."""
    clusters = emit_cluster_events(
        team_id=inputs.team_id,
        clustering_run_id=inputs.clustering_run_id,
        window_start=inputs.window_start,
        window_end=inputs.window_end,
        labels=inputs.labels,
        centroids=inputs.centroids,
        items=inputs.items,
        distances_matrix=np.array(inputs.distances),
        cluster_labels=inputs.cluster_labels,
        coords_2d=np.array(inputs.coords_2d),
        centroid_coords_2d=np.array(inputs.centroid_coords_2d),
        batch_run_ids=inputs.batch_run_ids,
        clustering_params=inputs.clustering_params,
        analysis_level=inputs.analysis_level,
        job_id=inputs.job_id,
        job_name=inputs.job_name,
        cluster_metrics=inputs.cluster_metrics,
    )

    return ClusteringResult(
        clustering_run_id=inputs.clustering_run_id,
        team_id=inputs.team_id,
        timestamp=inputs.window_end,
        window_start=inputs.window_start,
        window_end=inputs.window_end,
        metrics=ClusteringMetrics(
            total_items_analyzed=len(inputs.items),
            num_clusters=len(inputs.centroids),
        ),
        clusters=clusters,
    )


@activity.defn
async def emit_cluster_events_activity(inputs: EmitEventsActivityInputs) -> ClusteringResult:
    """Activity 3: Emit clustering results to ClickHouse.

    This activity builds the cluster data structures and emits the
    $ai_trace_clusters event containing all clustering metadata.

    Input: ~150 KB (all clustering data)
    Output: ClusteringResult with metrics and cluster info
    """
    async with Heartbeater():
        return await asyncio.to_thread(_emit_cluster_events, inputs)
