from dataclasses import dataclass, field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType


@dataclass(frozen=False)
class JenkinsEndpointConfig:
    name: str
    incremental_fields: list[IncrementalField]
    # STABLE field used to partition the Delta table — never an updated_at style field, which would
    # rewrite partitions on every sync. None for endpoints with no stable timestamp (e.g. jobs).
    partition_key: Optional[str] = None
    sort_mode: Literal["asc", "desc"] = "asc"
    primary_keys: list[str] = field(default_factory=lambda: ["url"])
    # True for endpoints that iterate one child request per discovered job (builds).
    fans_out_over_jobs: bool = False


# Jenkins exposes machine-readable data at any object's `/api/json`. There is no vendor-hosted
# instance and no cursor/page-token pagination — field selection and windowing use the `tree` query
# param (e.g. `tree=builds[number,result,timestamp]{0,100}`). The job catalog and per-job build
# history are the core streams for DORA metrics; the other tables hang off them.
#
# Jenkins has NO server-side "updated since" / timestamp filter on any endpoint. Builds are still
# synced incrementally because Jenkins returns a job's builds strictly newest-first and lets us
# window by index range, so we walk pages from the newest build and stop client-side as soon as we
# reach builds we've already synced (the `created_at` watermark) — a genuine bounded fetch, not a
# full-history re-walk. The job catalog itself has no stable cursor, so it is full refresh.
JENKINS_ENDPOINTS: dict[str, JenkinsEndpointConfig] = {
    "jobs": JenkinsEndpointConfig(
        name="jobs",
        # Jobs carry no creation timestamp, so there is no stable cursor or partition key. Discovery
        # recurses into Folders / Multibranch Pipelines, so the row set is the full flattened catalog.
        incremental_fields=[],
    ),
    "builds": JenkinsEndpointConfig(
        name="builds",
        # `timestamp` is the build's start time in epoch milliseconds and never changes once set. We
        # normalize it into a `created_at` ISO 8601 datetime on each row and both partition and sync
        # incrementally on that. A build's `result`/`duration` mutate after it first appears (a build
        # still running when synced), so a build that finishes after newer builds have landed won't be
        # re-fetched once it drops below the watermark — a full refresh re-pulls everything.
        partition_key="created_at",
        sort_mode="desc",
        fans_out_over_jobs=True,
        incremental_fields=[
            {
                "label": "created_at",
                "type": IncrementalFieldType.DateTime,
                "field": "created_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    # Current snapshot of every agent (and the built-in node), resolving the `builtOn` name of a build.
    # A node has no URL in the API; its display name is unique within an instance.
    "nodes": JenkinsEndpointConfig(
        name="nodes",
        incremental_fields=[],
        primary_keys=["displayName"],
    ),
    # Current snapshot of the build queue. Items leave the queue when their build starts, so each sync
    # replaces the table with what is waiting at that moment.
    "queue_items": JenkinsEndpointConfig(
        name="queue_items",
        incremental_fields=[],
        primary_keys=["id"],
    ),
    # One row per SCM commit attached to a build. Rides the same newest-first build walk and
    # `created_at` (build start) watermark as builds.
    "build_changes": JenkinsEndpointConfig(
        name="build_changes",
        partition_key="created_at",
        sort_mode="desc",
        fans_out_over_jobs=True,
        primary_keys=["build_url", "commitId"],
        incremental_fields=[
            {
                "label": "created_at",
                "type": IncrementalFieldType.DateTime,
                "field": "created_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    # One row per finished build that published a JUnit test report (JUnit plugin). One request per
    # build, so incremental sync matters more here. A build still running at sync time has no report
    # yet, and once newer builds move the watermark past it only a full refresh picks its report up.
    "test_reports": JenkinsEndpointConfig(
        name="test_reports",
        partition_key="created_at",
        sort_mode="desc",
        fans_out_over_jobs=True,
        primary_keys=["build_url"],
        incremental_fields=[
            {
                "label": "created_at",
                "type": IncrementalFieldType.DateTime,
                "field": "created_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    # Current snapshot of the instance's top-level views, each with the URLs of the jobs it lists.
    "views": JenkinsEndpointConfig(
        name="views",
        incremental_fields=[],
    ),
    # One row per stage of a finished Pipeline build (Pipeline Stage View plugin). One request per
    # Pipeline build, with the same watermark caveat as test_reports.
    "build_stages": JenkinsEndpointConfig(
        name="build_stages",
        partition_key="created_at",
        sort_mode="desc",
        fans_out_over_jobs=True,
        primary_keys=["build_url", "id"],
        incremental_fields=[
            {
                "label": "created_at",
                "type": IncrementalFieldType.DateTime,
                "field": "created_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    # One row per file a build archived. Rides the build walk with no extra request per build.
    "build_artifacts": JenkinsEndpointConfig(
        name="build_artifacts",
        partition_key="created_at",
        sort_mode="desc",
        fans_out_over_jobs=True,
        primary_keys=["build_url", "relativePath"],
        incremental_fields=[
            {
                "label": "created_at",
                "type": IncrementalFieldType.DateTime,
                "field": "created_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
}

ENDPOINTS = tuple(JENKINS_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in JENKINS_ENDPOINTS.items()
}
