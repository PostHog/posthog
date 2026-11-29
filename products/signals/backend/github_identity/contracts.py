from __future__ import annotations

from datetime import datetime
from uuid import UUID

from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum

from products.access_control.backend.facade.contracts import RoleSyncMode


class IdentityMatchStatus(LabeledStrEnum):
    VERIFIED = "verified", "Verified"
    CONFIRMED = "confirmed", "Confirmed"
    PROPOSED = "proposed", "Proposed"


class GitHubMemberMappingStatus(LabeledStrEnum):
    VERIFIED = "verified", "Verified"
    CONFIRMED = "confirmed", "Confirmed"
    PROPOSED = "proposed", "Proposed"
    UNMATCHED = "unmatched", "Unmatched"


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
    confidence: float
    reason: str
    last_evaluated_at: datetime | None
    updated_at: datetime


@frozen
class AppliedRoleSyncReference:
    id: UUID
    provider: str
    provider_organization_id: str
    provider_role_id: str
    provider_role_slug: str | None
    provider_role_name: str
    role_id: UUID
    role_name: str
    sync_mode: str
    role_created_by_sync: bool
    match_reason: str | None
    orphaned_at: datetime | None
    last_synced_at: datetime | None


@frozen
class GitHubIdentitySyncOutcome:
    verified_members: int
    proposed_members: int
    created_roles: int
    updated_roles: int
    proposed_roles: int
    orphaned_references: int
    skipped_missing_members_permission: bool
