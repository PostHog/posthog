from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Prefetch
from django.utils import timezone

import structlog
from social_django.models import UserSocialAuth

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.integrations.contracts import IntegrationRecord
from posthog.models import OrganizationMembership, Team, User
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration
from posthog.models.user_integration import UserIntegration

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import (
    ExternalRoleReference,
    OrganizationRole,
    RoleSyncMode,
    UpsertExternalRoleReferenceInput,
)
from products.signals.backend.github_identity.contracts import GitHubIdentitySyncOutcome, RoleSyncActionMode
from products.signals.backend.github_identity.evidence import (
    GitHubTeamSnapshot,
    PostHogRoleDossier,
    build_github_team_dossiers,
    build_github_user_dossiers,
    build_organization_member_dossiers,
    collect_repository_dossier_signals,
    fetch_github_user_profiles,
    is_bot_github_login,
)
from products.signals.backend.github_identity.llm_matcher import (
    MemberMatchResolution,
    match_github_teams_to_roles,
    match_github_users_to_members,
)
from products.signals.backend.models import GitHubMemberMapping

logger = structlog.get_logger(__name__)

GITHUB_PROVIDER = "github"
UNMATCHED_EVALUATION_COOLDOWN = timedelta(days=7)
_TEAM_PAGE_SIZE = 100
_MAX_TEAM_PAGES = 20
IDENTITY_PAGE_SIZE = 500

_creating_synced_role: ContextVar[bool] = ContextVar("signals_creating_synced_role", default=False)


@frozen
class OrgReconcileCounts:
    proposed_members: int
    created_roles: int
    updated_roles: int
    proposed_roles: int
    orphaned_references: int


class ExternalRoleSyncUnavailableError(RuntimeError):
    pass


def is_creating_synced_role() -> bool:
    return _creating_synced_role.get()


@contextmanager
def _suppress_role_created_trigger() -> Iterator[None]:
    token = _creating_synced_role.set(True)
    try:
        yield
    finally:
        _creating_synced_role.reset(token)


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


def _extract_oauth_github_identity(user: User) -> tuple[str, int | None] | None:
    for social in getattr(user, "_prefetched_objects_cache", {}).get("social_auth", ()):
        extra = social.extra_data if isinstance(social.extra_data, dict) else {}
        login = extra.get("login")
        if isinstance(login, str) and login.strip():
            raw_id = extra.get("id")
            return login.strip().lower(), int(raw_id) if isinstance(raw_id, int) else None

    for ui in getattr(user, "_prefetched_github_user_integrations", ()):
        gh_user = (ui.config or {}).get("github_user") if isinstance(ui.config, dict) else None
        if isinstance(gh_user, dict) and isinstance(gh_user.get("login"), str) and gh_user["login"].strip():
            raw_id = gh_user.get("id")
            return gh_user["login"].strip().lower(), int(raw_id) if isinstance(raw_id, int) else None

    raw_login = user.get_github_login()
    if raw_login and raw_login.strip():
        return raw_login.strip().lower(), None
    return None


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
            login_lc, gh_user_id = extracted
            verified_by_login.setdefault(login_lc, (membership, gh_user_id))

    now = timezone.now()
    verified_count = 0
    with transaction.atomic():
        existing_rows = list(GitHubMemberMapping.objects.select_for_update().filter(organization_id=organization_id))
        by_login = {row.github_login.lower(): row for row in existing_rows}
        by_gh_id = {row.github_user_id: row for row in existing_rows if row.github_user_id is not None}

        for login_lc, (membership, gh_user_id) in verified_by_login.items():
            row = by_login.get(login_lc)
            if row is None and gh_user_id is not None:
                renamed = by_gh_id.get(gh_user_id)
                if renamed is not None and renamed.github_login.lower() not in verified_by_login:
                    row = renamed
                    by_login.pop(renamed.github_login.lower(), None)
                    by_login[login_lc] = row

            if row is None:
                try:
                    row = GitHubMemberMapping.objects.create(
                        organization_id=organization_id,
                        organization_member=membership,
                        github_login=login_lc,
                        github_user_id=gh_user_id,
                        status=GitHubMemberMapping.Status.VERIFIED,
                        confidence=1.0,
                        reason="Linked via GitHub OAuth.",
                        last_evaluated_at=now,
                    )
                    by_login[login_lc] = row
                except IntegrityError:
                    continue
            else:
                changed = (
                    row.organization_member_id != membership.id
                    or row.github_login != login_lc
                    or row.status != GitHubMemberMapping.Status.VERIFIED
                    or (gh_user_id is not None and row.github_user_id != gh_user_id)
                )
                if changed:
                    row.organization_member = membership
                    row.github_login = login_lc
                    if gh_user_id is not None:
                        row.github_user_id = gh_user_id
                    row.status = GitHubMemberMapping.Status.VERIFIED
                    row.confidence = 1.0
                    row.reason = "Linked via GitHub OAuth."
                    row.last_evaluated_at = now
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
            verified_count += 1

        # Drop stale VERIFIED status when a member disconnected GitHub OAuth.
        for row in existing_rows:
            if row.status == GitHubMemberMapping.Status.VERIFIED and row.github_login.lower() not in verified_by_login:
                row.delete()

    return verified_count


def _fetch_github_org_team_snapshots(
    github: GitHubIntegration,
    github_org: str,
) -> tuple[list[GitHubTeamSnapshot] | None, bool]:
    raw_teams: list[dict[str, Any]] = []
    offset = 0
    for _ in range(_MAX_TEAM_PAGES):
        try:
            page, has_more = github.list_teams(limit=_TEAM_PAGE_SIZE, offset=offset)
        except GitHubIntegrationError:
            return None, True
        raw_teams.extend(page)
        if not has_more or not page:
            break
        offset += _TEAM_PAGE_SIZE

    snapshots: list[GitHubTeamSnapshot] = []
    for entry in raw_teams:
        slug = str(entry.get("slug") or "").strip().lower()
        name = str(entry.get("name") or slug).strip()
        description = str(entry.get("description") or "").strip()[:240]
        team_id = entry.get("id")
        if not slug or team_id is None:
            continue
        members_resp = github.list_team_members(github_org, slug)
        if not members_resp.get("success"):
            if members_resp.get("status_code") in (403, 404):
                return None, True
            logger.warning("signals.github_identity.team_members_failed", org=github_org, slug=slug)
            return None, False
        logins = tuple(
            sorted(
                {
                    str(login).strip().lower()
                    for login in (members_resp.get("logins") or [])
                    if isinstance(login, str) and str(login).strip() and not is_bot_github_login(str(login))
                }
            )
        )
        snapshots.append(
            GitHubTeamSnapshot(
                provider_organization_id=github_org,
                provider_role_id=str(team_id),
                slug=slug,
                name=name,
                description=description,
                member_logins=logins,
            )
        )
    return snapshots, False


def _persist_member_resolutions(
    *,
    organization_id: UUID,
    resolutions: Sequence[MemberMatchResolution],
    evaluated_at: datetime,
) -> int:
    if not resolutions:
        return 0
    proposed_count = 0
    with transaction.atomic():
        existing_rows = {
            row.github_login.lower(): row
            for row in GitHubMemberMapping.objects.select_for_update().filter(organization_id=organization_id)
        }
        for res in resolutions:
            existing = existing_rows.get(res.github_login)
            if existing is not None and existing.status in {
                GitHubMemberMapping.Status.VERIFIED,
                GitHubMemberMapping.Status.CONFIRMED,
            }:
                continue
            if res.organization_member_id is not None:
                if existing is None:
                    try:
                        GitHubMemberMapping.objects.create(
                            organization_id=organization_id,
                            organization_member_id=res.organization_member_id,
                            github_login=res.github_login,
                            github_user_id=res.github_user_id,
                            status=GitHubMemberMapping.Status.PROPOSED,
                            confidence=res.confidence,
                            reason=res.reason,
                            last_evaluated_at=evaluated_at,
                        )
                        proposed_count += 1
                    except IntegrityError:
                        continue
                else:
                    existing.organization_member_id = res.organization_member_id
                    if res.github_user_id is not None:
                        existing.github_user_id = res.github_user_id
                    existing.status = GitHubMemberMapping.Status.PROPOSED
                    existing.confidence = res.confidence
                    existing.reason = res.reason
                    existing.last_evaluated_at = evaluated_at
                    existing.save(
                        update_fields=[
                            "organization_member",
                            "github_user_id",
                            "status",
                            "confidence",
                            "reason",
                            "last_evaluated_at",
                            "updated_at",
                        ]
                    )
                    proposed_count += 1
            elif res.evaluated_by_llm:
                if existing is None:
                    try:
                        GitHubMemberMapping.objects.create(
                            organization_id=organization_id,
                            organization_member=None,
                            github_login=res.github_login,
                            github_user_id=res.github_user_id,
                            status=GitHubMemberMapping.Status.UNMATCHED,
                            confidence=0.0,
                            reason="",
                            last_evaluated_at=evaluated_at,
                        )
                    except IntegrityError:
                        continue
                else:
                    if res.github_user_id is not None:
                        existing.github_user_id = res.github_user_id
                    existing.organization_member = None
                    existing.status = GitHubMemberMapping.Status.UNMATCHED
                    existing.confidence = 0.0
                    existing.reason = ""
                    existing.last_evaluated_at = evaluated_at
                    existing.save(
                        update_fields=[
                            "organization_member",
                            "github_user_id",
                            "status",
                            "confidence",
                            "reason",
                            "last_evaluated_at",
                            "updated_at",
                        ]
                    )
    return proposed_count


def _find_matching_reference(
    team: GitHubTeamSnapshot,
    references: Sequence[ExternalRoleReference],
    claimed_ids: set[UUID],
) -> ExternalRoleReference | None:
    org_lc = team.provider_organization_id.lower()
    for ref in references:
        if ref.id in claimed_ids or ref.provider_organization_id.lower() != org_lc:
            continue
        if ref.provider_role_id.strip().lower() == team.provider_role_id.lower():
            return ref
    for ref in references:
        if ref.id in claimed_ids or ref.provider_organization_id.lower() != org_lc:
            continue
        if ref.provider_role_id.isdigit() and team.provider_role_id.isdigit():
            continue
        if (ref.provider_role_slug or "").strip().lower() == team.slug.lower():
            return ref
    return None


def _trusted_user_id_by_login(organization_id: UUID) -> dict[str, int]:
    rows = (
        GitHubMemberMapping.objects.filter(
            organization_id=organization_id,
            organization_member__isnull=False,
            organization_member__user__is_active=True,
            status__in=[GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED],
        )
        .select_related("organization_member")
        .values_list("github_login", "organization_member__user_id")
    )
    return {login.lower(): user_id for login, user_id in rows}


def _all_member_id_by_login(organization_id: UUID) -> dict[str, UUID]:
    rows = GitHubMemberMapping.objects.filter(
        organization_id=organization_id,
        organization_member__isnull=False,
        status__in=[
            GitHubMemberMapping.Status.VERIFIED,
            GitHubMemberMapping.Status.CONFIRMED,
            GitHubMemberMapping.Status.PROPOSED,
        ],
    ).values_list("github_login", "organization_member_id")
    return {login.lower(): member_id for login, member_id in rows if member_id is not None}


def evaluate_and_reconcile_org(
    *,
    organization_id: UUID,
    github_org: str,
    github: GitHubIntegration,
    team_id: int,
    snapshots: Sequence[GitHubTeamSnapshot],
    complete_org_team_list: bool,
    interactive: bool,
    focus_github_login: str | None = None,
) -> OrgReconcileCounts:
    """Run member + role inference and reconcile ``RoleExternalReference`` / ``RoleMembership`` rows."""
    now = timezone.now()
    existing_mappings = {
        row.github_login.lower(): row
        for row in GitHubMemberMapping.objects.filter(organization_id=organization_id).select_related(
            "organization_member"
        )
    }
    roles: list[OrganizationRole] = access_control_api.list_organization_roles(organization_id=organization_id)
    references: list[ExternalRoleReference] = [
        ref
        for ref in access_control_api.list_external_role_references(
            organization_id=organization_id, provider=GITHUB_PROVIDER
        )
        if ref.provider_organization_id.lower() == github_org.lower()
    ]

    claimed_ref_ids: set[UUID] = set()
    matched_ref_by_team_id: dict[str, ExternalRoleReference] = {}
    unmapped_teams: list[GitHubTeamSnapshot] = []
    for team in snapshots:
        ref = _find_matching_reference(team, references, claimed_ref_ids)
        if ref is not None:
            claimed_ref_ids.add(ref.id)
            matched_ref_by_team_id[team.provider_role_id] = ref
        else:
            unmapped_teams.append(team)

    team_logins = sorted({login for team in snapshots for login in team.member_logins})

    def _login_needs_evaluation(login: str) -> bool:
        if focus_github_login and login == focus_github_login.lower():
            existing = existing_mappings.get(login)
            return existing is None or existing.status not in {
                GitHubMemberMapping.Status.VERIFIED,
                GitHubMemberMapping.Status.CONFIRMED,
            }
        existing = existing_mappings.get(login)
        if existing is None:
            return True
        if existing.status in {
            GitHubMemberMapping.Status.VERIFIED,
            GitHubMemberMapping.Status.CONFIRMED,
            GitHubMemberMapping.Status.PROPOSED,
        }:
            return False
        if interactive or existing.last_evaluated_at is None:
            return True
        return existing.last_evaluated_at < now - UNMATCHED_EVALUATION_COOLDOWN

    unmapped_logins = [login for login in team_logins if _login_needs_evaluation(login)]
    if focus_github_login and focus_github_login.lower() not in unmapped_logins:
        if _login_needs_evaluation(focus_github_login.lower()):
            unmapped_logins.append(focus_github_login.lower())

    proposed_members = 0
    areas_by_login: Mapping[str, Counter[str]] = {}
    commits_by_login: Mapping[str, int] = {}
    commit_names_by_login: Mapping[str, str] = {}
    owned_paths_by_team: Mapping[str, Sequence[str]] = {}

    # Collect repository history + CODEOWNERS signals only when there is unmapped work to resolve.
    member_dossiers = build_organization_member_dossiers(organization_id=organization_id, roles=roles)
    confirmed_member_ids = {
        row.organization_member_id
        for row in existing_mappings.values()
        if row.organization_member_id is not None
        and row.status in {GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED}
    }
    unlinked_member_dossiers = [
        dossier for dossier in member_dossiers if dossier.organization_member_id not in confirmed_member_ids
    ]

    need_repo_evidence = bool(unmapped_teams) or (bool(unmapped_logins) and bool(unlinked_member_dossiers))
    if need_repo_evidence:
        repo_signals = collect_repository_dossier_signals(
            team_id=team_id,
            github=github,
            github_org=github_org,
            allow_sandbox_rebuild=not interactive,
        )
        areas_by_login = repo_signals.areas_by_login
        commits_by_login = repo_signals.commits_by_login
        commit_names_by_login = repo_signals.names_by_login
        owned_paths_by_team = repo_signals.owned_paths_by_team
        # Also include recent repo committers when active PostHog members still lack GitHub links.
        if unlinked_member_dossiers:
            for committer_login in commits_by_login:
                if committer_login not in unmapped_logins and _login_needs_evaluation(committer_login):
                    unmapped_logins.append(committer_login)

    if unmapped_logins and unlinked_member_dossiers:
        profiles = fetch_github_user_profiles(github, unmapped_logins)
        gh_user_dossiers = build_github_user_dossiers(
            candidate_logins=unmapped_logins,
            teams=snapshots,
            profiles_by_login=profiles,
            areas_by_login=areas_by_login,
            commits_by_login=commits_by_login,
            commit_names_by_login=commit_names_by_login,
        )
        rejected_by_login = {
            login: frozenset(row.rejected_organization_member_ids or ()) for login, row in existing_mappings.items()
        }
        member_resolutions = match_github_users_to_members(
            organization_id=organization_id,
            team_id=team_id,
            github_users=gh_user_dossiers,
            candidate_members=unlinked_member_dossiers,
            rejected_by_login=rejected_by_login,
        )
        proposed_members = _persist_member_resolutions(
            organization_id=organization_id,
            resolutions=member_resolutions,
            evaluated_at=now,
        )

    # Orphan disappeared references first so their slugs do not block recreated teams.
    orphaned_references = 0
    if complete_org_team_list:
        missing_ref_ids = [ref.id for ref in references if ref.id not in claimed_ref_ids and ref.orphaned_at is None]
        if missing_ref_ids:
            orphaned_references = access_control_api.mark_external_role_references_orphaned(
                organization_id=organization_id,
                reference_ids=missing_ref_ids,
                orphaned_at=now,
            )

    trusted_users = _trusted_user_id_by_login(organization_id)
    updated_roles = 0
    for team in snapshots:
        ref = matched_ref_by_team_id.get(team.provider_role_id)
        if ref is None:
            continue
        access_control_api.upsert_external_role_reference(
            organization_id=organization_id,
            input=UpsertExternalRoleReferenceInput(
                reference_id=ref.id,
                provider=GITHUB_PROVIDER,
                provider_organization_id=github_org,
                provider_role_id=team.provider_role_id,
                provider_role_slug=team.slug,
                provider_role_name=team.name,
                role_id=ref.role_id,
                sync_mode=ref.sync_mode,
                role_created_by_sync=ref.role_created_by_sync,
                match_reason=ref.match_reason,
                orphaned_at=None,
                last_synced_at=now,
            ),
        )
        if ref.sync_mode == RoleSyncMode.AUTO:
            if ref.role_created_by_sync and ref.role_name != team.name:
                access_control_api.rename_synced_role(
                    organization_id=organization_id,
                    role_id=ref.role_id,
                    preferred_role_name=team.name,
                    provider_organization_id=github_org,
                    provider_role_slug=team.slug,
                    provider_role_id=team.provider_role_id,
                )
            desired_users = {trusted_users[login] for login in team.member_logins if login in trusted_users}
            access_control_api.reconcile_role_memberships(
                organization_id=organization_id,
                role_id=ref.role_id,
                desired_user_ids=desired_users,
            )
        updated_roles += 1

    created_roles = 0
    proposed_roles = 0
    if unmapped_teams:
        member_id_by_user_id = {d.user_id: d.organization_member_id for d in member_dossiers}
        name_by_user_id = {d.user_id: (f"{d.first_name} {d.last_name}".strip() or d.email) for d in member_dossiers}
        mapped_role_ids = {ref.role_id for ref in references if ref.id in claimed_ref_ids}
        candidate_role_dossiers = [
            PostHogRoleDossier(
                role_id=role.id,
                name=role.name,
                member_ids=tuple(
                    member_id_by_user_id[uid] for uid in sorted(role.member_user_ids) if uid in member_id_by_user_id
                ),
                member_names=tuple(
                    name_by_user_id[uid] for uid in sorted(role.member_user_ids) if uid in name_by_user_id
                )[:15],
            )
            for role in roles
            if role.id not in mapped_role_ids
        ]
        all_member_ids_by_login = _all_member_id_by_login(organization_id)
        team_dossiers = build_github_team_dossiers(
            teams=unmapped_teams,
            owned_paths_by_team=owned_paths_by_team,
            areas_by_login=areas_by_login,
            member_id_by_login=all_member_ids_by_login,
        )
        team_resolutions = match_github_teams_to_roles(
            organization_id=organization_id,
            team_id=team_id,
            teams=team_dossiers,
            candidate_roles=candidate_role_dossiers,
        )
        res_by_slug = {r.slug: r for r in team_resolutions}
        for team in unmapped_teams:
            res = res_by_slug.get(team.slug)
            if res is not None and res.matched_role_id is not None:
                access_control_api.upsert_external_role_reference(
                    organization_id=organization_id,
                    input=UpsertExternalRoleReferenceInput(
                        provider=GITHUB_PROVIDER,
                        provider_organization_id=github_org,
                        provider_role_id=team.provider_role_id,
                        provider_role_slug=team.slug,
                        provider_role_name=team.name,
                        role_id=res.matched_role_id,
                        sync_mode=RoleSyncMode.PROPOSED,
                        role_created_by_sync=False,
                        match_reason=res.reason,
                        orphaned_at=None,
                        last_synced_at=now,
                    ),
                )
                proposed_roles += 1
            else:
                preferred_name = res.preferred_new_role_name if res is not None else team.name
                with _suppress_role_created_trigger():
                    created_ref = access_control_api.create_synced_role_with_reference(
                        organization_id=organization_id,
                        preferred_role_name=preferred_name,
                        provider=GITHUB_PROVIDER,
                        provider_organization_id=github_org,
                        provider_role_id=team.provider_role_id,
                        provider_role_slug=team.slug,
                        provider_role_name=team.name,
                        match_reason=res.reason if res and res.reason else None,
                        synced_at=now,
                    )
                desired_users = {trusted_users[login] for login in team.member_logins if login in trusted_users}
                access_control_api.reconcile_role_memberships(
                    organization_id=organization_id,
                    role_id=created_ref.role_id,
                    desired_user_ids=desired_users,
                )
                created_roles += 1

    return OrgReconcileCounts(
        proposed_members=proposed_members,
        created_roles=created_roles,
        updated_roles=updated_roles,
        proposed_roles=proposed_roles,
        orphaned_references=orphaned_references,
    )


def sync_organization_github_identity(
    *,
    organization_id: UUID | str,
    interactive: bool = False,
    focus_github_login: str | None = None,
) -> GitHubIdentitySyncOutcome:
    """Reconcile GitHub member mappings and GitHub team <-> PostHog role mappings for an organization."""
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    verified_members = seed_verified_oauth_member_mappings(org_id)
    integrations_by_org = org_github_integrations(org_id)
    if not integrations_by_org:
        return GitHubIdentitySyncOutcome(
            verified_members=verified_members,
            proposed_members=0,
            created_roles=0,
            updated_roles=0,
            proposed_roles=0,
            orphaned_references=0,
            skipped_missing_members_permission=False,
        )

    priority = Priority.NORMAL if interactive else Priority.BATCH
    proposed_members = 0
    created_roles = 0
    updated_roles = 0
    proposed_roles = 0
    orphaned_references = 0
    skipped_missing_permission = False

    for github_org, record in sorted(integrations_by_org.items()):
        if integration_lacks_members_permission(record):
            skipped_missing_permission = True
            continue
        github = GitHubIntegration(record, source="signals_github_identity", priority=priority)
        snapshots, missing_perm = _fetch_github_org_team_snapshots(github, github_org)
        if snapshots is None:
            if missing_perm:
                skipped_missing_permission = True
            continue
        counts = evaluate_and_reconcile_org(
            organization_id=org_id,
            github_org=github_org,
            github=github,
            team_id=record.team_id,
            snapshots=snapshots,
            complete_org_team_list=True,
            interactive=interactive,
            focus_github_login=focus_github_login,
        )
        proposed_members += counts.proposed_members
        created_roles += counts.created_roles
        updated_roles += counts.updated_roles
        proposed_roles += counts.proposed_roles
        orphaned_references += counts.orphaned_references

    return GitHubIdentitySyncOutcome(
        verified_members=verified_members,
        proposed_members=proposed_members,
        created_roles=created_roles,
        updated_roles=updated_roles,
        proposed_roles=proposed_roles,
        orphaned_references=orphaned_references,
        skipped_missing_members_permission=skipped_missing_permission,
    )


def apply_role_external_reference_sync(
    *,
    organization_id: UUID | str,
    reference_id: UUID | str,
    mode: RoleSyncActionMode,
) -> ExternalRoleReference:
    """Apply an admin-chosen sync mode (``once``, ``auto``, or ``manual``) to an external role reference."""
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    ref_id = reference_id if isinstance(reference_id, UUID) else UUID(str(reference_id))
    ref = access_control_api.get_external_role_reference(organization_id=org_id, reference_id=ref_id)

    if mode == RoleSyncActionMode.MANUAL:
        return access_control_api.upsert_external_role_reference(
            organization_id=org_id,
            input=UpsertExternalRoleReferenceInput(
                reference_id=ref.id,
                provider=ref.provider,
                provider_organization_id=ref.provider_organization_id,
                provider_role_id=ref.provider_role_id,
                provider_role_slug=ref.provider_role_slug,
                provider_role_name=ref.provider_role_name,
                role_id=ref.role_id,
                sync_mode=RoleSyncMode.MANUAL,
                role_created_by_sync=ref.role_created_by_sync,
                match_reason=ref.match_reason,
                orphaned_at=ref.orphaned_at,
                last_synced_at=ref.last_synced_at,
            ),
        )

    if ref.provider != GITHUB_PROVIDER:
        raise ExternalRoleSyncUnavailableError("Only GitHub external role references support automatic roster sync.")
    if ref.orphaned_at is not None:
        raise ExternalRoleSyncUnavailableError("This GitHub team was deleted on GitHub and cannot be synced.")

    github_org = ref.provider_organization_id.strip().lower()
    slug = (ref.provider_role_slug or "").strip().lower()
    if not slug:
        raise ExternalRoleSyncUnavailableError("This reference has no GitHub team slug to query.")

    integrations_by_org = org_github_integrations(org_id)
    record = integrations_by_org.get(github_org)
    if record is None or integration_lacks_members_permission(record):
        raise ExternalRoleSyncUnavailableError(
            "No connected GitHub installation with organization Members: Read permission was found for this team."
        )

    seed_verified_oauth_member_mappings(org_id)
    github = GitHubIntegration(record, source="signals_github_identity", priority=Priority.NORMAL)
    members_resp = github.list_team_members(github_org, slug)
    if not members_resp.get("success"):
        raise ExternalRoleSyncUnavailableError(
            "Could not read the GitHub team roster. Check that the GitHub App has organization Members: Read permission."
        )

    trusted_users = _trusted_user_id_by_login(org_id)
    desired_users = {
        trusted_users[str(login).strip().lower()]
        for login in (members_resp.get("logins") or [])
        if isinstance(login, str) and str(login).strip().lower() in trusted_users
    }
    access_control_api.reconcile_role_memberships(
        organization_id=org_id,
        role_id=ref.role_id,
        desired_user_ids=desired_users,
    )
    next_mode = RoleSyncMode.AUTO if mode == RoleSyncActionMode.AUTO else RoleSyncMode.MANUAL
    return access_control_api.upsert_external_role_reference(
        organization_id=org_id,
        input=UpsertExternalRoleReferenceInput(
            reference_id=ref.id,
            provider=ref.provider,
            provider_organization_id=ref.provider_organization_id,
            provider_role_id=ref.provider_role_id,
            provider_role_slug=ref.provider_role_slug,
            provider_role_name=ref.provider_role_name,
            role_id=ref.role_id,
            sync_mode=next_mode,
            role_created_by_sync=ref.role_created_by_sync,
            match_reason=None,
            orphaned_at=None,
            last_synced_at=timezone.now(),
        ),
    )
