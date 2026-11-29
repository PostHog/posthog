from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Prefetch
from django.utils import timezone

from social_django.models import UserSocialAuth

from posthog.dataclasses import frozen
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.integrations.contracts import IntegrationRecord
from posthog.models import OrganizationMembership, Team, User
from posthog.models.user_integration import UserIntegration

from products.signals.backend.models import GitHubMemberMapping

IDENTITY_PAGE_SIZE = 500


@frozen
class _OAuthIdentity:
    github_login: str
    github_user_id: int | None


def integration_lacks_members_permission(record: IntegrationRecord) -> bool:
    permissions = record.config.get("permissions")
    return isinstance(permissions, Mapping) and "members" not in permissions


def integration_is_github_organization(record: IntegrationRecord) -> bool:
    account = record.config.get("account")
    if not isinstance(account, Mapping):
        return False
    name = account.get("name")
    account_type = account.get("type")
    if not isinstance(name, str) or not name.strip():
        return False
    return account_type != "User"


def org_github_integrations(organization_id: UUID) -> dict[str, IntegrationRecord]:
    team_ids = tuple(Team.objects.filter(organization_id=organization_id).values_list("id", flat=True))
    if not team_ids:
        return {}
    by_github_org: dict[str, IntegrationRecord] = {}
    for record in IntegrationManager.github.oauth.list_across_teams(CrossTeamFilter(team_ids=team_ids)):
        if not integration_is_github_organization(record):
            continue
        org_login = str(record.config["account"]["name"]).strip().lower()
        existing = by_github_org.get(org_login)
        if existing is None or (
            integration_lacks_members_permission(existing) and not integration_lacks_members_permission(record)
        ):
            by_github_org[org_login] = record
    return by_github_org


def iter_team_github_identity_rows(created_by_ids: Sequence[int]) -> list[IntegrationRecord]:
    if not created_by_ids:
        return []
    rows: list[IntegrationRecord] = []
    after_id: int | None = None
    while True:
        page = IntegrationManager.github.any.list_across_teams(
            CrossTeamFilter(
                created_by_ids=tuple(created_by_ids),
                has_config_key="connecting_user_github_login",
                limit=IDENTITY_PAGE_SIZE,
                after_id=after_id,
            )
        )
        rows.extend(
            row
            for row in page
            if row.created_by_id is not None and row.config.get("connecting_user_github_login") is not None
        )
        if len(page) < IDENTITY_PAGE_SIZE:
            break
        after_id = page[-1].id
    return rows


def _extract_social_auth_identity(user: User) -> _OAuthIdentity | None:
    for social in getattr(user, "_prefetched_objects_cache", {}).get("social_auth", ()):
        if not isinstance(social.extra_data, dict):
            continue
        login = social.extra_data.get("login")
        if isinstance(login, str) and login.strip():
            raw_id = social.extra_data.get("id")
            return _OAuthIdentity(
                github_login=login.strip().lower(),
                github_user_id=int(raw_id) if isinstance(raw_id, int) else None,
            )
    return None


def _extract_user_integration_identity(user: User) -> _OAuthIdentity | None:
    for ui in getattr(user, "_prefetched_github_user_integrations", ()):
        if not isinstance(ui.config, dict):
            continue
        gh_user = ui.config.get("github_user")
        if not isinstance(gh_user, dict):
            continue
        login = gh_user.get("login")
        if isinstance(login, str) and login.strip():
            raw_id = gh_user.get("id")
            return _OAuthIdentity(
                github_login=login.strip().lower(),
                github_user_id=int(raw_id) if isinstance(raw_id, int) else None,
            )
    return None


def _extract_oauth_github_identity(user: User) -> _OAuthIdentity | None:
    if (social_identity := _extract_social_auth_identity(user)) is not None:
        return social_identity
    if (integration_identity := _extract_user_integration_identity(user)) is not None:
        return integration_identity
    raw_login = user.get_github_login()
    if raw_login and raw_login.strip():
        return _OAuthIdentity(github_login=raw_login.strip().lower(), github_user_id=None)
    return None


def _collect_verified_oauth_by_login(
    memberships: Sequence[OrganizationMembership],
) -> dict[str, tuple[OrganizationMembership, int | None]]:
    team_rows_by_user: dict[int, list[IntegrationRecord]] = {m.user_id: [] for m in memberships}
    for integration_row in iter_team_github_identity_rows(list(team_rows_by_user)):
        if integration_row.created_by_id in team_rows_by_user:
            team_rows_by_user[integration_row.created_by_id].append(integration_row)

    verified_by_login: dict[str, tuple[OrganizationMembership, int | None]] = {}
    for membership in memberships:
        user = membership.user
        user._prefetched_github_integrations = team_rows_by_user[user.id]  # type: ignore[attr-defined]
        extracted = _extract_oauth_github_identity(user)
        if extracted is not None:
            verified_by_login.setdefault(extracted.github_login, (membership, extracted.github_user_id))
    return verified_by_login


def _update_verified_oauth_row(
    row: GitHubMemberMapping,
    *,
    membership: OrganizationMembership,
    login_lc: str,
    gh_user_id: int | None,
    evaluated_at: datetime,
) -> None:
    changed = (
        row.organization_member_id != membership.id
        or row.github_login != login_lc
        or row.status != GitHubMemberMapping.Status.VERIFIED
        or (gh_user_id is not None and row.github_user_id != gh_user_id)
    )
    if not changed:
        return
    row.organization_member = membership
    row.github_login = login_lc
    if gh_user_id is not None:
        row.github_user_id = gh_user_id
    row.status = GitHubMemberMapping.Status.VERIFIED
    row.confidence = 1.0
    row.reason = "Linked via GitHub OAuth."
    row.last_evaluated_at = evaluated_at
    row.save(
        update_fields=[
            "organization_member",
            "github_login",
            "github_user_id",
            "status",
            "confidence",
            "reason",
            "last_evaluated_at",
            "updated_at",
        ]
    )


def _upsert_verified_oauth_row(
    *,
    organization_id: UUID,
    login_lc: str,
    membership: OrganizationMembership,
    gh_user_id: int | None,
    by_login: dict[str, GitHubMemberMapping],
    by_gh_id: Mapping[int, GitHubMemberMapping],
    verified_logins: Mapping[str, object],
    evaluated_at: datetime,
) -> bool:
    row = by_login.get(login_lc)
    if row is None and gh_user_id is not None:
        renamed = by_gh_id.get(gh_user_id)
        if renamed is not None and renamed.github_login.lower() not in verified_logins:
            row = renamed
            by_login.pop(renamed.github_login.lower(), None)
            by_login[login_lc] = row

    if row is None:
        try:
            by_login[login_lc] = GitHubMemberMapping.objects.create(
                organization_id=organization_id,
                organization_member=membership,
                github_login=login_lc,
                github_user_id=gh_user_id,
                status=GitHubMemberMapping.Status.VERIFIED,
                confidence=1.0,
                reason="Linked via GitHub OAuth.",
                last_evaluated_at=evaluated_at,
            )
        except IntegrityError:
            return False
        return True

    _update_verified_oauth_row(
        row,
        membership=membership,
        login_lc=login_lc,
        gh_user_id=gh_user_id,
        evaluated_at=evaluated_at,
    )
    return True


def seed_verified_oauth_member_mappings(organization_id: UUID) -> int:
    """Sync GitHub OAuth and UserIntegration links into ``GitHubMemberMapping(status=VERIFIED)``."""
    memberships = list(
        OrganizationMembership.objects.filter(organization_id=organization_id, user__is_active=True)
        .select_related("user")
        .prefetch_related(
            Prefetch(
                "user__integrations",
                UserIntegration.objects.filter(kind=UserIntegration.IntegrationKind.GITHUB),
                to_attr="_prefetched_github_user_integrations",
            ),
            Prefetch("user__social_auth", UserSocialAuth.objects.filter(provider="github")),
        )
        .order_by("user_id")
    )
    if not memberships:
        return 0

    verified_by_login = _collect_verified_oauth_by_login(memberships)
    now = timezone.now()
    verified_count = 0
    with transaction.atomic():
        existing_rows = list(GitHubMemberMapping.objects.select_for_update().filter(organization_id=organization_id))
        by_login = {row.github_login.lower(): row for row in existing_rows}
        by_gh_id = {row.github_user_id: row for row in existing_rows if row.github_user_id is not None}

        for login_lc, (membership, gh_user_id) in verified_by_login.items():
            if _upsert_verified_oauth_row(
                organization_id=organization_id,
                login_lc=login_lc,
                membership=membership,
                gh_user_id=gh_user_id,
                by_login=by_login,
                by_gh_id=by_gh_id,
                verified_logins=verified_by_login,
                evaluated_at=now,
            ):
                verified_count += 1

        # Drop stale VERIFIED status when a member disconnected GitHub OAuth.
        for row in existing_rows:
            if row.status == GitHubMemberMapping.Status.VERIFIED and row.github_login.lower() not in verified_by_login:
                row.delete()

    return verified_count
