"""Public GitHub <-> PostHog identity and role mapping service offered by Self-driving.

Read functions (``likely_role``, ``likely_roles``, ``likely_member``, ``likely_members``,
``likely_github_login``, ``likely_github_logins``) perform indexed Postgres lookups only and
never invoke GitHub APIs or LLMs on the request path.
"""

from __future__ import annotations

from products.signals.backend.github_identity.contracts import (
    GitHubIdentitySyncStatus as GitHubIdentitySyncStatus,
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
    likely_github_login as likely_github_login,
    likely_github_logins as likely_github_logins,
    likely_member as likely_member,
    likely_members as likely_members,
    likely_role as likely_role,
    likely_roles as likely_roles,
    list_github_member_mappings as list_github_member_mappings,
    review_member_mapping as review_member_mapping,
    upsert_manual_member_mapping as upsert_manual_member_mapping,
    user_can_manage_organization_github_identity as user_can_manage_organization_github_identity,
)
from products.signals.backend.github_identity.oauth_sync import (
    GitHubRoleSourceBusy as GitHubRoleSourceBusy,
    guard_github_project_deletion as guard_github_project_deletion,
    guard_github_role_source_disconnect as guard_github_role_source_disconnect,
)


def enqueue_github_identity_webhook(
    *,
    installation_id: str,
    action: str,
    github_org_login: str,
    github_team_id: int,
    github_team_slug: str,
    github_team_name: str,
    refresh_ancestors: bool = True,
) -> None:
    from products.signals.backend.tasks import process_github_identity_webhook_task  # noqa: PLC0415

    process_github_identity_webhook_task.delay(
        installation_id=installation_id,
        action=action,
        github_org_login=github_org_login,
        github_team_id=github_team_id,
        github_team_slug=github_team_slug,
        github_team_name=github_team_name,
        refresh_ancestors=refresh_ancestors,
    )
