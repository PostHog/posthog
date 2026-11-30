"""Public GitHub <-> PostHog identity and role mapping service offered by Self-driving.

Read functions (``likely_role``, ``likely_roles``, ``likely_member``, ``likely_members``,
``likely_github_login``, ``likely_github_logins``) perform indexed Postgres lookups only and
never invoke GitHub APIs or LLMs on the request path.
"""

from __future__ import annotations

from uuid import UUID

from posthog.models.user import User

from products.access_control.backend.facade.api import (
    ExternalRoleReferenceNotFoundError as ExternalRoleReferenceNotFoundError,
)
from products.access_control.backend.facade.contracts import ExternalRoleReference as ExternalRoleReference
from products.signals.backend.github_identity.contracts import (
    GitHubIdentitySyncOutcome as GitHubIdentitySyncOutcome,
    GitHubMemberMappingRecord as GitHubMemberMappingRecord,
    GitHubMemberMappingStatus as GitHubMemberMappingStatus,
    IdentityMatchStatus as IdentityMatchStatus,
    LikelyGitHubLogin as LikelyGitHubLogin,
    LikelyMember as LikelyMember,
    LikelyRole as LikelyRole,
    RoleSyncActionMode as RoleSyncActionMode,
)
from products.signals.backend.github_identity.lookup import (
    GitHubMemberMappingNotFoundError as GitHubMemberMappingNotFoundError,
    InvalidGitHubMemberMappingError as InvalidGitHubMemberMappingError,
    VerifiedGitHubMemberMappingError as VerifiedGitHubMemberMappingError,
    delete_member_mapping as delete_member_mapping,
    get_pending_member_mapping_for_user as get_pending_member_mapping_for_user,
    likely_github_login as likely_github_login,
    likely_github_logins as likely_github_logins,
    likely_member as likely_member,
    likely_members as likely_members,
    likely_role as likely_role,
    likely_roles as likely_roles,
    list_github_member_mappings as list_github_member_mappings,
    user_can_manage_organization_github_identity as user_can_manage_organization_github_identity,
)


class ExternalRoleSyncUnavailableError(RuntimeError):
    """Raised when the external provider roster cannot be read to apply a role sync mode."""


def is_organization_github_identity_sync_in_progress(organization_id: UUID | str) -> bool:
    from products.signals.backend.github_identity.triggers import is_org_sync_in_progress  # noqa: PLC0415

    return is_org_sync_in_progress(organization_id)


def request_on_demand_organization_github_identity_sync(
    *,
    organization_id: UUID | str,
) -> GitHubIdentitySyncOutcome:
    from products.signals.backend.github_identity.triggers import (  # noqa: PLC0415
        request_on_demand_organization_github_identity_sync as _request_sync,
    )

    return _request_sync(organization_id=organization_id)


def sync_organization_github_identity(
    *,
    organization_id: UUID | str,
    interactive: bool = False,
    force: bool = False,
    allow_sandbox: bool = True,
) -> GitHubIdentitySyncOutcome:
    from products.signals.backend.github_identity.service import (  # noqa: PLC0415 - keep GitHub and sandbox clients off facade import path
        sync_organization_github_identity as _sync,
    )

    return _sync(
        organization_id=organization_id,
        interactive=interactive,
        force=force,
        allow_sandbox=allow_sandbox,
    )


def apply_role_external_reference_sync(
    *,
    organization_id: UUID | str,
    reference_id: UUID | str,
    mode: RoleSyncActionMode,
) -> ExternalRoleReference:
    from products.signals.backend.github_identity.service import (  # noqa: PLC0415 - keep GitHub and sandbox clients off facade import path
        ExternalRoleSyncUnavailableError as _ServiceUnavailableError,
        apply_role_external_reference_sync as _apply_sync,
    )

    try:
        return _apply_sync(organization_id=organization_id, reference_id=reference_id, mode=mode)
    except _ServiceUnavailableError as exc:
        raise ExternalRoleSyncUnavailableError(str(exc)) from exc


def confirm_github_member_mapping(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    actor_user: User,
    require_self: bool = False,
) -> GitHubMemberMappingRecord:
    from products.signals.backend.github_identity.triggers import (  # noqa: PLC0415
        confirm_member_mapping_and_enqueue_sync,
    )

    return confirm_member_mapping_and_enqueue_sync(
        organization_id=organization_id,
        mapping_id=mapping_id,
        actor_user=actor_user,
        require_self=require_self,
    )


def reject_github_member_mapping(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    actor_user: User,
    require_self: bool = False,
) -> GitHubMemberMappingRecord:
    from products.signals.backend.github_identity.triggers import (
        reject_member_mapping_and_enqueue_sync,  # noqa: PLC0415
    )

    return reject_member_mapping_and_enqueue_sync(
        organization_id=organization_id,
        mapping_id=mapping_id,
        actor_user=actor_user,
        require_self=require_self,
    )


def upsert_manual_github_member_mapping(
    *,
    organization_id: UUID | str,
    github_login: str,
    organization_member_id: UUID | str,
    actor_user: User,
) -> GitHubMemberMappingRecord:
    from products.signals.backend.github_identity.triggers import (  # noqa: PLC0415
        upsert_manual_member_mapping_and_enqueue_sync,
    )

    return upsert_manual_member_mapping_and_enqueue_sync(
        organization_id=organization_id,
        github_login=github_login,
        organization_member_id=organization_member_id,
        actor_user=actor_user,
    )


def enqueue_github_identity_webhook(
    *,
    installation_id: str,
    action: str,
    github_org_login: str,
    github_team_id: int,
    github_team_slug: str,
    github_team_name: str,
    member_login: str | None = None,
) -> None:
    from products.signals.backend.tasks import process_github_identity_webhook_task  # noqa: PLC0415

    process_github_identity_webhook_task.delay(
        installation_id=installation_id,
        action=action,
        github_org_login=github_org_login,
        github_team_id=github_team_id,
        github_team_slug=github_team_slug,
        github_team_name=github_team_name,
        member_login=member_login,
    )


__all__ = [
    "ExternalRoleReference",
    "ExternalRoleReferenceNotFoundError",
    "ExternalRoleSyncUnavailableError",
    "GitHubIdentitySyncOutcome",
    "GitHubMemberMappingNotFoundError",
    "GitHubMemberMappingRecord",
    "GitHubMemberMappingStatus",
    "IdentityMatchStatus",
    "InvalidGitHubMemberMappingError",
    "LikelyGitHubLogin",
    "LikelyMember",
    "LikelyRole",
    "RoleSyncActionMode",
    "VerifiedGitHubMemberMappingError",
    "apply_role_external_reference_sync",
    "confirm_github_member_mapping",
    "delete_member_mapping",
    "enqueue_github_identity_webhook",
    "get_pending_member_mapping_for_user",
    "is_organization_github_identity_sync_in_progress",
    "likely_github_login",
    "likely_github_logins",
    "likely_member",
    "likely_members",
    "likely_role",
    "likely_roles",
    "list_github_member_mappings",
    "reject_github_member_mapping",
    "request_on_demand_organization_github_identity_sync",
    "sync_organization_github_identity",
    "upsert_manual_github_member_mapping",
    "user_can_manage_organization_github_identity",
]
