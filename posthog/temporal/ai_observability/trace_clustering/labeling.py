"""LLM-based cluster labeling for trace clustering workflow.

This module provides cluster labeling using a LangGraph agent that can
iteratively explore cluster structure and generate high-quality labels.
"""

from datetime import datetime
from typing import Any

import numpy as np

from posthog.models.team import Team
from posthog.temporal.ai_observability.trace_clustering.data import fetch_item_summaries
from posthog.temporal.ai_observability.trace_clustering.labeling_agent import run_labeling_agent
from posthog.temporal.ai_observability.trace_clustering.labeling_agent.state import ClusterTraceData, TraceMetadata
from posthog.temporal.ai_observability.trace_clustering.models import (
    AnalysisLevel,
    ClusterItem,
    ClusterLabel,
    TraceLabelingMetadata,
)

from products.ai_observability.backend.facade.clustering_runtime import NOISE_CLUSTER_ID


def label_daily_clusters(
    team: Team,
    clusters: list[dict[str, Any]],
    batch_run_ids: dict[str, str],
    start: datetime,
    cutoff: datetime,
    level: AnalysisLevel,
    run_id: str,
    job_id: str,
) -> dict[int, dict[str, str]]:
    items, labels, metadata, centroids = [], [], [], []
    for cluster in sorted(clusters, key=lambda c: c["cluster_id"]):
        cluster_id = cluster["cluster_id"]
        if cluster_id != NOISE_CLUSTER_ID:
            centroids.append([cluster["centroid_x"], cluster["centroid_y"]])
        for member in cluster["traces"].values():
            items.append(ClusterItem(trace_id=member["trace_id"], generation_id=member.get("generation_id")))
            labels.append(cluster_id)
            metadata.append(
                TraceLabelingMetadata(
                    x=member["x"],
                    y=member["y"],
                    rank=member["rank"],
                    distance_to_centroid=member["distance_to_centroid"],
                )
            )
    if not items:
        return {}
    result = generate_cluster_labels(
        team=team,
        items=items,
        labels=labels,
        item_metadata=metadata,
        centroid_coords_2d=centroids,
        window_start=start,
        window_end=cutoff,
        batch_run_ids=batch_run_ids,
        analysis_level=level,
        clustering_run_id=run_id,
        clustering_job_id=job_id,
        daily_run=True,
    )
    return {key: {"title": label.title, "description": label.description} for key, label in result.items()}


def generate_cluster_labels(
    team: Team,
    items: list[ClusterItem],
    labels: list[int],
    item_metadata: list[TraceLabelingMetadata],
    centroid_coords_2d: list[list[float]],
    window_start: datetime,
    window_end: datetime,
    batch_run_ids: dict[str, str] | None = None,
    analysis_level: AnalysisLevel = "trace",
    trace_id: str = "",
    session_id: str = "",
    clustering_run_id: str = "",
    clustering_job_id: str = "",
    daily_run: bool = False,
) -> dict[int, ClusterLabel]:
    """Generate titles and descriptions for all clusters using the labeling agent.

    The agent has tools to explore cluster structure and iteratively generate
    high-quality, distinctive labels for each cluster.

    Args:
        team: Team object for HogQL queries
        items: List of all items being clustered with explicit trace_id and generation_id
        labels: Cluster assignments for each item (-1 = noise/outliers)
        item_metadata: Precomputed per-item metadata (x, y, distance, rank)
        centroid_coords_2d: UMAP 2D coordinates for each centroid
        window_start: Start of time window
        window_end: End of time window
        batch_run_ids: Dict mapping item_id -> batch_run_id for linking to summaries
        analysis_level: "trace" or "generation" - determines which event type to query

    Returns:
        Dict mapping cluster_id -> ClusterLabel
    """
    labels_array = np.array(labels)
    unique_cluster_ids = np.unique(labels_array)

    # Build cluster data structure for the agent
    cluster_data = _build_cluster_data(
        items=items,
        labels=labels_array,
        item_metadata=item_metadata,
        centroid_coords_2d=centroid_coords_2d,
        unique_cluster_ids=unique_cluster_ids,
    )

    # Get item IDs for summaries lookup (generation_id for generation-level, trace_id for trace-level)
    item_ids = [item.generation_id if item.generation_id else item.trace_id for item in items]

    # Fetch summaries for all items
    all_summaries = fetch_item_summaries(
        team=team,
        item_ids=item_ids,
        batch_run_ids=batch_run_ids or {},
        window_start=window_start,
        window_end=window_end,
        analysis_level=analysis_level,
        daily_job_id=clustering_job_id if daily_run else None,
    )

    # Run the labeling agent
    result_labels = run_labeling_agent(
        team_id=team.id,
        cluster_data=cluster_data,
        all_trace_summaries=all_summaries,
        trace_id=trace_id,
        session_id=session_id,
        clustering_run_id=clustering_run_id,
        clustering_job_id=clustering_job_id,
        analysis_level=analysis_level,
    )

    return result_labels


def _build_cluster_data(
    items: list[ClusterItem],
    labels: np.ndarray,
    item_metadata: list[TraceLabelingMetadata],
    centroid_coords_2d: list[list[float]],
    unique_cluster_ids: np.ndarray,
) -> dict[int, ClusterTraceData]:
    """Build the cluster data structure expected by the labeling agent.

    Uses precomputed per-item metadata to build the cluster structure.
    """
    cluster_data: dict[int, ClusterTraceData] = {}
    centroid_coords = np.array(centroid_coords_2d) if centroid_coords_2d else np.zeros((0, 2))

    # Map non-noise cluster IDs to centroid indices
    non_noise_ids = sorted([int(cid) for cid in unique_cluster_ids if cid != NOISE_CLUSTER_ID])
    cluster_to_centroid_idx = {cid: idx for idx, cid in enumerate(non_noise_ids)}

    for cluster_id in unique_cluster_ids:
        cluster_id_int = int(cluster_id)

        # Get indices of items in this cluster
        cluster_mask = labels == cluster_id
        cluster_item_indices = np.where(cluster_mask)[0]
        cluster_size = len(cluster_item_indices)

        if cluster_size == 0:
            continue

        # Get centroid coordinates
        if cluster_id == NOISE_CLUSTER_ID:
            # For noise cluster, compute mean of noise item coordinates
            noise_x = np.mean([item_metadata[i].x for i in cluster_item_indices])
            noise_y = np.mean([item_metadata[i].y for i in cluster_item_indices])
            centroid_x, centroid_y = float(noise_x), float(noise_y)
        else:
            centroid_idx = cluster_to_centroid_idx.get(cluster_id_int)
            if centroid_idx is not None and centroid_idx < len(centroid_coords):
                centroid_x = float(centroid_coords[centroid_idx, 0])
                centroid_y = float(centroid_coords[centroid_idx, 1])
            else:
                # Fallback to mean of cluster item coordinates
                cluster_x = np.mean([item_metadata[i].x for i in cluster_item_indices])
                cluster_y = np.mean([item_metadata[i].y for i in cluster_item_indices])
                centroid_x, centroid_y = float(cluster_x), float(cluster_y)

        # Build item metadata for this cluster using precomputed values
        # Key by item_id (generation_id for generation-level, trace_id for trace-level)
        traces_metadata: dict[str, TraceMetadata] = {}
        for item_idx in cluster_item_indices:
            item = items[item_idx]
            item_id = item.generation_id if item.generation_id else item.trace_id
            meta = item_metadata[item_idx]
            traces_metadata[item_id] = {
                "trace_id": item.trace_id,  # Always include parent trace_id for navigation
                "title": "",  # Will be filled from summaries by the agent
                "rank": meta.rank,
                "distance_to_centroid": meta.distance_to_centroid,
                "x": meta.x,
                "y": meta.y,
            }

        cluster_data[cluster_id_int] = ClusterTraceData(
            cluster_id=cluster_id_int,
            size=cluster_size,
            centroid_x=centroid_x,
            centroid_y=centroid_y,
            traces=traces_metadata,
        )

    return cluster_data
