import json
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from typing import Self

from posthog.dataclasses import frozen

from ..clustering.constants import NOISE_CLUSTER_ID, TRACE_TREND_DAY_EVENT
from ..clustering.runs import is_manual_run
from .cluster_queries import ClusterRunRow
from .trace_queries import read_text


@frozen
class TraceCluster:
    run_id: str
    run_at: datetime
    job_id: str | None
    job_name: str | None
    cluster_id: int
    title: str | None
    description: str | None

    @property
    def is_outlier(self) -> bool:
        return self.cluster_id == NOISE_CLUSTER_ID

    @property
    def label(self) -> str:
        if self.title is not None:
            return self.title
        return "Outliers" if self.is_outlier else f"Cluster {self.cluster_id}"


def _parsed_clusters(raw: str | None) -> list[object]:
    if raw is None:
        return []
    try:
        clusters = json.loads(raw)
    except ValueError:
        return []
    return clusters if isinstance(clusters, list) else []


def _memberships(trace_id: str, run: ClusterRunRow) -> Iterator[TraceCluster]:
    run_id = read_text(run.run_id)
    if run_id is None:
        return
    for cluster in _parsed_clusters(run.clusters):
        if not isinstance(cluster, Mapping):
            continue
        cluster_id = cluster.get("cluster_id")
        traces = cluster.get("traces")
        if isinstance(cluster_id, bool) or not isinstance(cluster_id, int) or not isinstance(traces, Mapping):
            continue
        if trace_id in traces:
            yield TraceCluster(
                run_id=run_id,
                run_at=run.timestamp,
                job_id=read_text(run.job_id),
                job_name=read_text(run.job_name),
                cluster_id=cluster_id,
                title=read_text(cluster.get("title")),
                description=read_text(cluster.get("description")),
            )


@frozen
class ClusterMemberships:
    clusters: tuple[TraceCluster, ...]

    @classmethod
    def of(cls, trace_id: str, runs: Sequence[ClusterRunRow]) -> Self:
        # Rolling runs overlap. Keep the latest for each job alongside its independent daily membership.
        newest_by_job: dict[tuple[str | None, str | None], TraceCluster] = {}
        for run in runs:
            daily = run.event == TRACE_TREND_DAY_EVENT
            if not daily and is_manual_run(run.run_id, run.job_id):
                continue
            for membership in _memberships(trace_id, run):
                job = (membership.job_id, membership.run_id if daily else None)
                current = newest_by_job.get(job)
                if current is None or membership.run_at > current.run_at:
                    newest_by_job[job] = membership
        return cls(
            clusters=tuple(
                sorted(newest_by_job.values(), key=lambda c: (c.is_outlier, -c.run_at.timestamp(), c.run_id))
            )
        )
