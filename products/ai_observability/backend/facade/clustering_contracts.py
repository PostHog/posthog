from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from posthog.enums import LabeledStrEnum

from ..logic.clustering.constants import LATEST_RUN_LOOKBACK_DAYS, TOP_CLUSTER_COUNT, ClusterTrendLevel
from .contracts import Contract

ClusterTrendStatus = Literal["New", "Returning", "Continuing", "Disappeared"]


class ClusterTrendGroup(Contract):
    id: UUID
    title: str
    description: str
    first_seen: date
    count: int
    examples: list[str] = Field(description="Representative item IDs from this day.")
    share: float = Field(
        description="Percentage of the day's full sample in this group, including unassigned items in the denominator."
    )
    previous_share: float | None = Field(description="Share on the previous clustered day for this job and scope.")
    change: float | None = Field(description="Difference from the previous share in percentage points.")
    status: ClusterTrendStatus | None


class ClusterTrendDay(Contract):
    job_id: UUID
    job_name: str
    analysis_level: ClusterTrendLevel
    run_id: str
    day: date
    sampled: int
    unassigned: int
    clustered: bool
    previous_day: date | None
    groups: list[ClusterTrendGroup]


class ClusterTrendHistory(Contract):
    days: list[ClusterTrendDay]


class LatestClusterRunStatus(LabeledStrEnum):
    NOT_SET_UP = "not_set_up"
    NO_RUN = "no_run"
    OK = "ok"


class TopCluster(Contract):
    id: int = Field(description="The cluster's id within its run.")
    title: str = Field(description="The cluster's title, written when the run labelled its clusters.")
    size: int = Field(description="How many items the run placed in the cluster.")
    share: float = Field(
        description="The cluster's size over the items the run analysed, from 0 to 1. Outliers count among the items "
        "analysed, so the shares of a run's clusters can add up to less than 1. Zero when the run analysed no items."
    )


class ClusterRunSummary(Contract):
    id: str = Field(description="The run's id, as the clusters page reads it.")
    job_name: str = Field(description="The name of the clustering job the run belongs to.")
    ran_at: datetime = Field(description="When the run finished and recorded its clusters.")
    window_start: datetime = Field(description="The start of the time window the run analysed.")
    window_end: datetime = Field(description="The end of the time window the run analysed.")
    window_days: int = Field(description="The length of the time window the run analysed, in whole days, at least 1.")
    items_analysed: int = Field(description="How many items the run analysed, outliers included.")
    clusters: list[TopCluster] = Field(
        description=f"The run's {TOP_CLUSTER_COUNT} largest clusters, largest first, without outliers. Fewer when the "
        "run found fewer."
    )


class LatestClusterRun(Contract):
    status: LatestClusterRunStatus = Field(
        description="`not_set_up` when no scheduled run can come: clustering is off, the organization has not "
        "approved AI data processing, or the project has no enabled traces job. `no_run` when "
        f"scheduled runs can come and none has landed in the last {LATEST_RUN_LOOKBACK_DAYS} days. `ok` when a run "
        "is shown."
    )
    run: ClusterRunSummary | None = Field(
        description="The newest scheduled run of one enabled traces job: the default traces job when it has a run, "
        "else the oldest enabled traces job that has one. Null unless the status is `ok`."
    )
