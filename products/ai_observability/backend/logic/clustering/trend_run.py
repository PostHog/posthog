from collections.abc import Sequence
from typing import Any

import numpy as np
from sklearn.decomposition import PCA

from posthog.dataclasses import frozen


@frozen
class TrendItem:
    id: str
    embedding: Sequence[float]
    trace_id: str
    timestamp: str
    batch_run_id: str = ""


def snapshot_clusters(
    sample: list[TrendItem], membership: dict[str, list[str]], groups: list[dict[str, Any]], level: str
) -> list[dict[str, Any]]:
    if not sample:
        return []
    indexes = {item.id: i for i, item in enumerate(sample)}
    vectors = np.asarray([item.embedding for item in sample], dtype=np.float64)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True).clip(min=1e-12)
    xy = (
        PCA(n_components=2, svd_solver="randomized", random_state=42).fit_transform(vectors)
        if len(sample) > 1
        else np.zeros((1, 2))
    )
    clusters: list[dict[str, Any]] = []
    for local_id, group in enumerate([*groups, {"id": "unassigned"}]):
        members = membership[group["id"]]
        if not members:
            continue
        points = np.array([indexes[id] for id in members])
        center = vectors[points].mean(axis=0)
        distance = 1 - (vectors[points] @ center) / max(np.linalg.norm(center), 1e-12)
        traces = {}
        for rank, pos in enumerate(np.argsort(distance, kind="stable")):
            i = points[pos]
            item = sample[i]
            traces[item.id] = {
                "trace_id": item.trace_id,
                **({"generation_id": item.id} if level == "generation" else {}),
                "rank": rank,
                "distance_to_centroid": float(distance[pos]),
                "timestamp": item.timestamp,
                "x": float(xy[i, 0]),
                "y": float(xy[i, 1]),
            }
        noise = group["id"] == "unassigned"
        cx, cy = xy[points].mean(axis=0)
        clusters.append(
            {
                "cluster_id": -1 if noise else local_id,
                "trend_id": None if noise else group["id"],
                "size": len(members),
                "traces": traces,
                "centroid": [],
                "centroid_x": float(cx),
                "centroid_y": float(cy),
            }
        )
    return clusters
