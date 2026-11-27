"""Contract types of the feature flags facade."""

from dataclasses import field
from datetime import datetime
from typing import Any

from posthog.dataclasses import frozen


@frozen
class ReplicationLinkProject:
    id: int
    name: str


@frozen
class ReplicationLink:
    id: int
    source_project: ReplicationLinkProject
    target_project: ReplicationLinkProject
    created_at: datetime


@frozen
class ReplicationTarget:
    project_id: int
    project_name: str
    status: str
    replica_flag_id: int | None
    last_synced_at: datetime | None
    last_error: str | None
    detached_by: str | None = None
    detached_at: datetime | None = None
    replicated_parts: list[str] = field(default_factory=list)


@frozen
class ReplicaSource:
    flag_id: int
    flag_key: str
    project_id: int
    project_name: str


@frozen
class SourceSave:
    """The values a flag save leaves the flag with, and what it asks of the replication."""

    key: str
    name: str
    bucketing_identifier: str | None
    filters: dict[str, Any]
    replicate_to: list[int] | None
    take_over_existing_flags: bool
    condition_ids: list[str | None] | None
    deleted: bool = False
    # Only for a replica: the person confirmed that the edit stops its replication.
    stop_replication: bool = False
    # The parts the replicas keep in sync, or None to leave them as they are.
    replicated_parts: list[str] | None = None
    is_remote_configuration: bool = False
    # The projects the request's credential may reach, or None when it may reach every project.
    reachable_project_ids: frozenset[int] | None = None


@frozen
class SourceSavePlan:
    # Projects to add, with the existing flag that each replica takes over, or None.
    added: dict[int, int | None] = field(default_factory=dict)
    # FeatureFlagReplica rows of the projects to remove.
    removed: list[int] = field(default_factory=list)
    # The condition IDs to store, or None to leave them as they are.
    condition_ids: list[str] | None = None
    # Only for a replica: the save detaches it from its source.
    detach_replica: bool = False
    # The parts that every replica keeps in sync, a new one included, or None to leave them as they are.
    replicated_parts: list[str] | None = None


@frozen
class ReplicationPreviewFlag:
    name: str
    filters: dict[str, Any]
    id: int | None = None
    active: bool | None = None


@frozen
class ReplicationPreview:
    project_id: int
    existing_flag: ReplicationPreviewFlag | None
    replicated: ReplicationPreviewFlag
    blockers: list[str]
