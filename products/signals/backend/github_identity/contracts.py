from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum

from products.access_control.backend.facade.contracts import RoleSyncMode


class AgentMemberDecision(BaseModel):
    github_login: str
    organization_member_id: UUID | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""


class AgentTeamDecision(BaseModel):
    provider_organization_id: str
    slug: str
    matched_role_id: UUID | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""


class GitHubIdentityAgentOutput(BaseModel):
    matches: list[AgentMemberDecision] = Field(default_factory=list)
    teams: list[AgentTeamDecision] = Field(default_factory=list)


class IdentityMatchStatus(LabeledStrEnum):
    VERIFIED = "verified", "Verified"
    CONFIRMED = "confirmed", "Confirmed"
    PROPOSED = "proposed", "Proposed"


class GitHubMemberMappingStatus(LabeledStrEnum):
    VERIFIED = "verified", "Verified"
    CONFIRMED = "confirmed", "Confirmed"
    PROPOSED = "proposed", "Proposed"
    UNMATCHED = "unmatched", "Unmatched"


class GitHubIdentitySyncStatus(LabeledStrEnum):
    IDLE = "idle", "Idle"
    RUNNING = "running", "Running"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"


class RoleSyncActionMode(LabeledStrEnum):
    ONCE = "once", "Sync once"
    AUTO = "auto", "Keep in sync"
    MANUAL = "manual", "Manual only"


@frozen
class LikelyRole:
    id: UUID
    name: str
    provider_organization_id: str
    provider_role_id: str
    provider_role_slug: str | None
    sync_mode: RoleSyncMode
    status: IdentityMatchStatus
    match_reason: str | None = None


@frozen
class LikelyMember:
    organization_member_id: UUID
    user_id: int
    user_uuid: UUID
    email: str
    first_name: str
    last_name: str
    github_login: str
    status: IdentityMatchStatus
    confidence: float
    reason: str


@frozen
class LikelyGitHubLogin:
    user_id: int
    user_uuid: UUID
    organization_member_id: UUID
    github_login: str
    status: IdentityMatchStatus
    confidence: float
    reason: str


@frozen
class GitHubMemberMappingRecord:
    id: UUID
    organization_member_id: UUID | None
    user_id: int | None
    user_uuid: UUID | None
    user_email: str | None
    user_first_name: str | None
    user_last_name: str | None
    github_login: str
    github_user_id: int | None
    status: GitHubMemberMappingStatus
    role_sync_approved: bool
    confidence: float
    reason: str
    last_evaluated_at: datetime | None
    updated_at: datetime


@frozen
class GitHubIdentitySyncDispatch:
    sync_queued: bool
    skipped_missing_members_permission: bool = False


@frozen
class GitHubIdentitySyncOutcome:
    verified_members: int
    proposed_members: int = 0
    updated_roles: int = 0
    proposed_roles: int = 0
    orphaned_references: int = 0
    skipped_missing_members_permission: bool = False
    matcher_failed: bool = False
