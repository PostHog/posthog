from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from uuid import UUID

from django.db import IntegrityError, transaction
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration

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
    OrganizationMemberDossier,
    PostHogRoleDossier,
    RepositoryDossierSignals,
    build_github_team_dossiers,
    build_github_user_dossiers,
    build_organization_member_dossiers,
    collect_repository_dossier_signals,
    fetch_github_user_profiles,
    parse_clean_team_logins,
)
from products.signals.backend.github_identity.llm_matcher import (
    MemberMatchResolution,
    match_github_teams_to_roles,
    match_github_users_to_members,
)
from products.signals.backend.github_identity.oauth_sync import (
    integration_lacks_members_permission,
    org_github_integrations,
    seed_verified_oauth_member_mappings,
)
from products.signals.backend.models import GitHubMemberMapping

logger = structlog.get_logger(__name__)

GITHUB_PROVIDER = "github"
UNMATCHED_EVALUATION_COOLDOWN = timedelta(days=7)
_TEAM_PAGE_SIZE = 100
_MAX_TEAM_PAGES = 20

_creating_synced_role: ContextVar[bool] = ContextVar("signals_creating_synced_role", default=False)


@frozen
class OrgReconcileCounts:
    proposed_members: int
    created_roles: int
    updated_roles: int
    proposed_roles: int
    orphaned_references: int


@frozen
class _TeamSnapshotsFetchResult:
    snapshots: list[GitHubTeamSnapshot] | None
    missing_permission: bool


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


def _list_raw_github_org_teams(github: GitHubIntegration) -> list[Mapping[str, object]] | None:
    raw_teams: list[Mapping[str, object]] = []
    offset = 0
    for _ in range(_MAX_TEAM_PAGES):
        try:
            page, has_more = github.list_teams(limit=_TEAM_PAGE_SIZE, offset=offset)
        except GitHubIntegrationError:
            return None
        raw_teams.extend(page)
        if not has_more or not page:
            break
        offset += _TEAM_PAGE_SIZE
    return raw_teams


def _fetch_github_org_team_snapshots(
    github: GitHubIntegration,
    github_org: str,
) -> _TeamSnapshotsFetchResult:
    raw_teams = _list_raw_github_org_teams(github)
    if raw_teams is None:
        return _TeamSnapshotsFetchResult(snapshots=None, missing_permission=True)

    snapshots: list[GitHubTeamSnapshot] = []
    for entry in raw_teams:
        raw_slug = entry.get("slug")
        slug = raw_slug.strip().lower() if isinstance(raw_slug, str) else ""
        team_id = entry.get("id")
        if not slug or team_id is None:
            continue
        members_resp = github.list_team_members(github_org, slug)
        if not members_resp.get("success"):
            missing_perm = members_resp.get("status_code") in (403, 404)
            if not missing_perm:
                logger.warning("signals.github_identity.team_members_failed", org=github_org, slug=slug)
            return _TeamSnapshotsFetchResult(snapshots=None, missing_permission=missing_perm)
        raw_name = entry.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else slug
        raw_desc = entry.get("description")
        description = raw_desc.strip()[:240] if isinstance(raw_desc, str) else ""
        snapshots.append(
            GitHubTeamSnapshot(
                provider_organization_id=github_org,
                provider_role_id=str(team_id),
                slug=slug,
                name=name,
                description=description,
                member_logins=parse_clean_team_logins(members_resp.get("logins")),
            )
        )
    return _TeamSnapshotsFetchResult(snapshots=snapshots, missing_permission=False)


def _upsert_evaluated_member_mapping(
    *,
    organization_id: UUID,
    existing: GitHubMemberMapping | None,
    organization_member_id: UUID | None,
    github_login: str,
    github_user_id: int | None,
    status: GitHubMemberMapping.Status,
    confidence: float,
    reason: str,
    evaluated_at: datetime,
) -> bool:
    if existing is None:
        try:
            GitHubMemberMapping.objects.create(
                organization_id=organization_id,
                organization_member_id=organization_member_id,
                github_login=github_login,
                github_user_id=github_user_id,
                status=status,
                confidence=confidence,
                reason=reason,
                last_evaluated_at=evaluated_at,
            )
        except IntegrityError:
            return False
        return True

    existing.organization_member_id = organization_member_id
    if github_user_id is not None:
        existing.github_user_id = github_user_id
    existing.status = status
    existing.confidence = confidence
    existing.reason = reason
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
    return True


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
                if _upsert_evaluated_member_mapping(
                    organization_id=organization_id,
                    existing=existing,
                    organization_member_id=res.organization_member_id,
                    github_login=res.github_login,
                    github_user_id=res.github_user_id,
                    status=GitHubMemberMapping.Status.PROPOSED,
                    confidence=res.confidence,
                    reason=res.reason,
                    evaluated_at=evaluated_at,
                ):
                    proposed_count += 1
            elif res.evaluated_by_llm:
                _upsert_evaluated_member_mapping(
                    organization_id=organization_id,
                    existing=existing,
                    organization_member_id=None,
                    github_login=res.github_login,
                    github_user_id=res.github_user_id,
                    status=GitHubMemberMapping.Status.UNMATCHED,
                    confidence=0.0,
                    reason="",
                    evaluated_at=evaluated_at,
                )
    return proposed_count


@frozen
class _PartitionedTeams:
    claimed_ref_ids: set[UUID]
    matched_ref_by_team_id: dict[str, ExternalRoleReference]
    unmapped_teams: list[GitHubTeamSnapshot]


@frozen
class _UnmappedTeamCounts:
    created_roles: int
    proposed_roles: int


def _find_matching_reference(
    team: GitHubTeamSnapshot,
    references: Sequence[ExternalRoleReference],
    claimed_ids: set[UUID],
) -> ExternalRoleReference | None:
    org_lc = team.provider_organization_id.lower()
    eligible = [
        ref for ref in references if ref.id not in claimed_ids and ref.provider_organization_id.lower() == org_lc
    ]
    team_id_lc = team.provider_role_id.lower()
    for ref in eligible:
        if ref.provider_role_id.strip().lower() == team_id_lc:
            return ref
    slug_lc = team.slug.lower()
    for ref in eligible:
        if ref.provider_role_id.isdigit() and team.provider_role_id.isdigit():
            continue
        if ref.provider_role_slug and ref.provider_role_slug.strip().lower() == slug_lc:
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


def _partition_teams_by_reference(
    snapshots: Sequence[GitHubTeamSnapshot],
    references: Sequence[ExternalRoleReference],
) -> _PartitionedTeams:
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
    return _PartitionedTeams(
        claimed_ref_ids=claimed_ref_ids,
        matched_ref_by_team_id=matched_ref_by_team_id,
        unmapped_teams=unmapped_teams,
    )


def _login_needs_evaluation(
    login: str,
    *,
    existing_mappings: Mapping[str, GitHubMemberMapping],
    focus_login_lc: str | None,
    interactive: bool,
    now: datetime,
) -> bool:
    existing = existing_mappings.get(login)
    if focus_login_lc and login == focus_login_lc:
        return existing is None or existing.status not in {
            GitHubMemberMapping.Status.VERIFIED,
            GitHubMemberMapping.Status.CONFIRMED,
        }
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


def _collect_candidate_logins(
    snapshots: Sequence[GitHubTeamSnapshot],
    *,
    existing_mappings: Mapping[str, GitHubMemberMapping],
    focus_login_lc: str | None,
    interactive: bool,
    now: datetime,
) -> list[str]:
    team_logins = sorted({login for team in snapshots for login in team.member_logins})
    unmapped = [
        login
        for login in team_logins
        if _login_needs_evaluation(
            login,
            existing_mappings=existing_mappings,
            focus_login_lc=focus_login_lc,
            interactive=interactive,
            now=now,
        )
    ]
    if focus_login_lc and focus_login_lc not in unmapped:
        if _login_needs_evaluation(
            focus_login_lc,
            existing_mappings=existing_mappings,
            focus_login_lc=focus_login_lc,
            interactive=interactive,
            now=now,
        ):
            unmapped.append(focus_login_lc)
    return unmapped


def _evaluate_unmapped_members(
    *,
    organization_id: UUID,
    team_id: int,
    github: GitHubIntegration,
    snapshots: Sequence[GitHubTeamSnapshot],
    unmapped_logins: Sequence[str],
    unlinked_member_dossiers: Sequence[OrganizationMemberDossier],
    existing_mappings: Mapping[str, GitHubMemberMapping],
    repo_signals: RepositoryDossierSignals,
    evaluated_at: datetime,
) -> int:
    profiles = fetch_github_user_profiles(github, unmapped_logins)
    gh_user_dossiers = build_github_user_dossiers(
        candidate_logins=unmapped_logins,
        teams=snapshots,
        profiles_by_login=profiles,
        areas_by_login=repo_signals.areas_by_login,
        commits_by_login=repo_signals.commits_by_login,
        commit_names_by_login=repo_signals.names_by_login,
    )
    rejected_by_login = {
        login: frozenset(row.rejected_organization_member_ids or ()) for login, row in existing_mappings.items()
    }
    resolutions = match_github_users_to_members(
        organization_id=organization_id,
        team_id=team_id,
        github_users=gh_user_dossiers,
        candidate_members=unlinked_member_dossiers,
        rejected_by_login=rejected_by_login,
    )
    return _persist_member_resolutions(
        organization_id=organization_id,
        resolutions=resolutions,
        evaluated_at=evaluated_at,
    )


def _sync_matched_team_references(
    *,
    organization_id: UUID,
    github_org: str,
    snapshots: Sequence[GitHubTeamSnapshot],
    matched_ref_by_team_id: Mapping[str, ExternalRoleReference],
    trusted_users: Mapping[str, int],
    synced_at: datetime,
) -> int:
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
                last_synced_at=synced_at,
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
    return updated_roles


def _build_candidate_role_dossiers(
    *,
    roles: Sequence[OrganizationRole],
    mapped_role_ids: set[UUID],
    member_dossiers: Sequence[OrganizationMemberDossier],
) -> list[PostHogRoleDossier]:
    member_id_by_user_id = {d.user_id: d.organization_member_id for d in member_dossiers}
    name_by_user_id = {
        d.user_id: full_name if (full_name := f"{d.first_name} {d.last_name}".strip()) else d.email
        for d in member_dossiers
    }
    return [
        PostHogRoleDossier(
            role_id=role.id,
            name=role.name,
            member_ids=tuple(
                member_id_by_user_id[uid] for uid in sorted(role.member_user_ids) if uid in member_id_by_user_id
            ),
            member_names=tuple(name_by_user_id[uid] for uid in sorted(role.member_user_ids) if uid in name_by_user_id)[
                :15
            ],
        )
        for role in roles
        if role.id not in mapped_role_ids
    ]


def _reconcile_unmapped_teams(
    *,
    organization_id: UUID,
    team_id: int,
    github_org: str,
    unmapped_teams: Sequence[GitHubTeamSnapshot],
    roles: Sequence[OrganizationRole],
    mapped_role_ids: set[UUID],
    member_dossiers: Sequence[OrganizationMemberDossier],
    repo_signals: RepositoryDossierSignals,
    trusted_users: Mapping[str, int],
    synced_at: datetime,
) -> _UnmappedTeamCounts:
    candidate_roles = _build_candidate_role_dossiers(
        roles=roles,
        mapped_role_ids=mapped_role_ids,
        member_dossiers=member_dossiers,
    )
    team_dossiers = build_github_team_dossiers(
        teams=unmapped_teams,
        owned_paths_by_team=repo_signals.owned_paths_by_team,
        areas_by_login=repo_signals.areas_by_login,
        member_id_by_login=_all_member_id_by_login(organization_id),
    )
    resolutions = match_github_teams_to_roles(
        organization_id=organization_id,
        team_id=team_id,
        teams=team_dossiers,
        candidate_roles=candidate_roles,
    )
    if resolutions is None:
        return _UnmappedTeamCounts(created_roles=0, proposed_roles=0)
    res_by_slug = {r.slug: r for r in resolutions}
    created_roles = 0
    proposed_roles = 0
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
                    last_synced_at=synced_at,
                ),
            )
            proposed_roles += 1
            continue

        preferred_name = res.preferred_new_role_name if res is not None else team.name
        match_reason = res.reason if res is not None and res.reason else None
        with _suppress_role_created_trigger():
            created_ref = access_control_api.create_synced_role_with_reference(
                organization_id=organization_id,
                preferred_role_name=preferred_name,
                provider=GITHUB_PROVIDER,
                provider_organization_id=github_org,
                provider_role_id=team.provider_role_id,
                provider_role_slug=team.slug,
                provider_role_name=team.name,
                match_reason=match_reason,
                synced_at=synced_at,
            )
        desired_users = {trusted_users[login] for login in team.member_logins if login in trusted_users}
        access_control_api.reconcile_role_memberships(
            organization_id=organization_id,
            role_id=created_ref.role_id,
            desired_user_ids=desired_users,
        )
        created_roles += 1
    return _UnmappedTeamCounts(created_roles=created_roles, proposed_roles=proposed_roles)


def _extend_logins_from_committers(
    unmapped_logins: list[str],
    commits_by_login: Mapping[str, int],
    *,
    existing_mappings: Mapping[str, GitHubMemberMapping],
    focus_login_lc: str | None,
    interactive: bool,
    now: datetime,
) -> None:
    for committer_login in commits_by_login:
        if committer_login in unmapped_logins:
            continue
        if _login_needs_evaluation(
            committer_login,
            existing_mappings=existing_mappings,
            focus_login_lc=focus_login_lc,
            interactive=interactive,
            now=now,
        ):
            unmapped_logins.append(committer_login)


def _orphan_missing_references(
    organization_id: UUID,
    references: Sequence[ExternalRoleReference],
    claimed_ref_ids: set[UUID],
    orphaned_at: datetime,
) -> int:
    missing_ref_ids = [ref.id for ref in references if ref.id not in claimed_ref_ids and ref.orphaned_at is None]
    if not missing_ref_ids:
        return 0
    return access_control_api.mark_external_role_references_orphaned(
        organization_id=organization_id,
        reference_ids=missing_ref_ids,
        orphaned_at=orphaned_at,
    )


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
    focus_login_lc = focus_github_login.lower() if focus_github_login else None
    existing_mappings = {
        row.github_login.lower(): row
        for row in GitHubMemberMapping.objects.filter(organization_id=organization_id).select_related(
            "organization_member"
        )
    }
    roles = access_control_api.list_organization_roles(organization_id=organization_id)
    references = [
        ref
        for ref in access_control_api.list_external_role_references(
            organization_id=organization_id, provider=GITHUB_PROVIDER
        )
        if ref.provider_organization_id.lower() == github_org.lower()
    ]
    partitioned = _partition_teams_by_reference(snapshots, references)
    unmapped_logins = _collect_candidate_logins(
        snapshots,
        existing_mappings=existing_mappings,
        focus_login_lc=focus_login_lc,
        interactive=interactive,
        now=now,
    )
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

    repo_signals = RepositoryDossierSignals(
        areas_by_login={}, commits_by_login={}, names_by_login={}, owned_paths_by_team={}
    )
    if partitioned.unmapped_teams or (unmapped_logins and unlinked_member_dossiers):
        repo_signals = collect_repository_dossier_signals(
            team_id=team_id,
            github=github,
            github_org=github_org,
            allow_sandbox_rebuild=not interactive,
        )
        if unlinked_member_dossiers:
            _extend_logins_from_committers(
                unmapped_logins,
                repo_signals.commits_by_login,
                existing_mappings=existing_mappings,
                focus_login_lc=focus_login_lc,
                interactive=interactive,
                now=now,
            )

    proposed_members = 0
    if unmapped_logins and unlinked_member_dossiers:
        proposed_members = _evaluate_unmapped_members(
            organization_id=organization_id,
            team_id=team_id,
            github=github,
            snapshots=snapshots,
            unmapped_logins=unmapped_logins,
            unlinked_member_dossiers=unlinked_member_dossiers,
            existing_mappings=existing_mappings,
            repo_signals=repo_signals,
            evaluated_at=now,
        )

    # Orphan disappeared references first so their slugs do not block recreated teams.
    orphaned_references = (
        _orphan_missing_references(organization_id, references, partitioned.claimed_ref_ids, now)
        if complete_org_team_list
        else 0
    )
    trusted_users = _trusted_user_id_by_login(organization_id)
    updated_roles = _sync_matched_team_references(
        organization_id=organization_id,
        github_org=github_org,
        snapshots=snapshots,
        matched_ref_by_team_id=partitioned.matched_ref_by_team_id,
        trusted_users=trusted_users,
        synced_at=now,
    )
    unmapped_counts = (
        _reconcile_unmapped_teams(
            organization_id=organization_id,
            team_id=team_id,
            github_org=github_org,
            unmapped_teams=partitioned.unmapped_teams,
            roles=roles,
            mapped_role_ids={ref.role_id for ref in references if ref.id in partitioned.claimed_ref_ids},
            member_dossiers=member_dossiers,
            repo_signals=repo_signals,
            trusted_users=trusted_users,
            synced_at=now,
        )
        if partitioned.unmapped_teams
        else _UnmappedTeamCounts(created_roles=0, proposed_roles=0)
    )

    return OrgReconcileCounts(
        proposed_members=proposed_members,
        created_roles=unmapped_counts.created_roles,
        updated_roles=updated_roles,
        proposed_roles=unmapped_counts.proposed_roles,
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
        fetch_result = _fetch_github_org_team_snapshots(github, github_org)
        if fetch_result.snapshots is None:
            if fetch_result.missing_permission:
                skipped_missing_permission = True
            continue
        counts = evaluate_and_reconcile_org(
            organization_id=org_id,
            github_org=github_org,
            github=github,
            team_id=record.team_id,
            snapshots=fetch_result.snapshots,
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


def _fetch_syncable_reference_team_logins(
    org_id: UUID,
    ref: ExternalRoleReference,
) -> tuple[str, ...]:
    if ref.provider != GITHUB_PROVIDER:
        raise ExternalRoleSyncUnavailableError("Only GitHub external role references support automatic roster sync.")
    if ref.orphaned_at is not None:
        raise ExternalRoleSyncUnavailableError("This GitHub team was deleted on GitHub and cannot be synced.")

    github_org = ref.provider_organization_id.strip().lower()
    slug = (ref.provider_role_slug or "").strip().lower()
    if not slug:
        raise ExternalRoleSyncUnavailableError("This reference has no GitHub team slug to query.")

    record = org_github_integrations(org_id).get(github_org)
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
    return parse_clean_team_logins(members_resp.get("logins"))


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

    team_logins = _fetch_syncable_reference_team_logins(org_id, ref)
    trusted_users = _trusted_user_id_by_login(org_id)
    desired_users = {trusted_users[login] for login in team_logins if login in trusted_users}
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
