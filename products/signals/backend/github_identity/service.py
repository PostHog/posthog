from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from uuid import UUID

from django.core.cache import cache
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
from products.signals.backend.github_identity.oauth_sync import (
    integration_lacks_members_permission,
    org_github_integrations,
    seed_verified_oauth_member_mappings,
)
from products.signals.backend.github_identity.sandbox_matcher import (
    GitHubTeamSnapshot,
    MemberMatchResolution,
    TeamRoleResolution,
    build_candidate_role_contexts,
    build_organization_member_contexts,
    parse_clean_team_logins,
    resolve_github_identity_in_sandbox,
)
from products.signals.backend.models import GitHubMemberMapping

logger = structlog.get_logger(__name__)

GITHUB_PROVIDER = "github"
SANDBOX_EVALUATION_COOLDOWN = timedelta(hours=24)
SANDBOX_EVALUATION_COOLDOWN_SECONDS = int(SANDBOX_EVALUATION_COOLDOWN.total_seconds())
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
    ran_sandbox: bool


@frozen
class _TeamSnapshotsFetchResult:
    snapshots: list[GitHubTeamSnapshot] | None
    missing_permission: bool
    complete_org_team_list: bool = False


@frozen
class _PartitionedTeams:
    claimed_ref_ids: set[UUID]
    matched_ref_by_team_id: dict[str, ExternalRoleReference]
    unmapped_teams: list[GitHubTeamSnapshot]


@frozen
class _UnmappedTeamCounts:
    created_roles: int
    proposed_roles: int


@frozen
class _OrgSandboxEvaluation:
    proposed_members: int
    team_resolutions: Sequence[TeamRoleResolution] | None
    ran_sandbox: bool


class ExternalRoleSyncUnavailableError(RuntimeError):
    pass


def _normalize_org_uuid(organization_id: UUID | str) -> UUID:
    return organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))


def sandbox_cooldown_cache_key(organization_id: UUID | str) -> str:
    return f"signals:github_identity:sandbox_cooldown:{_normalize_org_uuid(organization_id)}"


def is_org_sandbox_on_cooldown(organization_id: UUID | str) -> bool:
    return bool(cache.get(sandbox_cooldown_cache_key(organization_id)))


def mark_org_sandbox_evaluated(organization_id: UUID | str) -> None:
    cache.set(sandbox_cooldown_cache_key(organization_id), "1", timeout=SANDBOX_EVALUATION_COOLDOWN_SECONDS)


def is_creating_synced_role() -> bool:
    return _creating_synced_role.get()


@contextmanager
def _suppress_role_created_trigger() -> Iterator[None]:
    token = _creating_synced_role.set(True)
    try:
        yield
    finally:
        _creating_synced_role.reset(token)


def _list_raw_github_org_teams(github: GitHubIntegration) -> tuple[list[Mapping[str, object]], bool]:
    raw_teams: list[Mapping[str, object]] = []
    for page_number in range(_MAX_TEAM_PAGES):
        page, has_more = github.list_teams(limit=_TEAM_PAGE_SIZE, offset=page_number * _TEAM_PAGE_SIZE)
        raw_teams.extend(page)
        if not has_more or not page:
            return raw_teams, not has_more
    return raw_teams, False


def _fetch_github_org_team_snapshots(
    github: GitHubIntegration,
    github_org: str,
) -> _TeamSnapshotsFetchResult:
    try:
        raw_teams, complete_org_team_list = _list_raw_github_org_teams(github)
    except GitHubIntegrationError:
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
    return _TeamSnapshotsFetchResult(
        snapshots=snapshots, missing_permission=False, complete_org_team_list=complete_org_team_list
    )


def _upsert_evaluated_member_mapping(
    *,
    organization_id: UUID,
    existing: GitHubMemberMapping | None,
    organization_member_id: UUID | None,
    github_login: str,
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
                status=status,
                confidence=confidence,
                reason=reason,
                last_evaluated_at=evaluated_at,
            )
        except IntegrityError:
            return False
        return True

    existing.organization_member_id = organization_member_id
    existing.status = status
    existing.confidence = confidence
    existing.reason = reason
    existing.last_evaluated_at = evaluated_at
    existing.save(
        update_fields=[
            "organization_member",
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
                    status=GitHubMemberMapping.Status.PROPOSED,
                    confidence=res.confidence,
                    reason=res.reason,
                    evaluated_at=evaluated_at,
                ):
                    proposed_count += 1
            else:
                _upsert_evaluated_member_mapping(
                    organization_id=organization_id,
                    existing=existing,
                    organization_member_id=None,
                    github_login=res.github_login,
                    status=GitHubMemberMapping.Status.UNMATCHED,
                    confidence=0.0,
                    reason="",
                    evaluated_at=evaluated_at,
                )
    return proposed_count


def find_matching_external_role_reference(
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


def trusted_user_id_by_login(organization_id: UUID) -> dict[str, int]:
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


def _partition_teams_by_reference(
    snapshots: Sequence[GitHubTeamSnapshot],
    references: Sequence[ExternalRoleReference],
) -> _PartitionedTeams:
    claimed_ref_ids: set[UUID] = set()
    matched_ref_by_team_id: dict[str, ExternalRoleReference] = {}
    unmapped_teams: list[GitHubTeamSnapshot] = []
    for team in snapshots:
        ref = find_matching_external_role_reference(team, references, claimed_ref_ids)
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
    force: bool,
    now: datetime,
) -> bool:
    existing = existing_mappings.get(login)
    if existing is None:
        return True
    if existing.status in {
        GitHubMemberMapping.Status.VERIFIED,
        GitHubMemberMapping.Status.CONFIRMED,
        GitHubMemberMapping.Status.PROPOSED,
    }:
        return False
    if force or existing.last_evaluated_at is None:
        return True
    return existing.last_evaluated_at < now - UNMATCHED_EVALUATION_COOLDOWN


def _collect_candidate_logins(
    snapshots: Sequence[GitHubTeamSnapshot],
    *,
    existing_mappings: Mapping[str, GitHubMemberMapping],
    force: bool,
    now: datetime,
) -> list[str]:
    team_logins = sorted({login for team in snapshots for login in team.member_logins})
    return [
        login
        for login in team_logins
        if _login_needs_evaluation(login, existing_mappings=existing_mappings, force=force, now=now)
    ]


def sync_matched_team_references(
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


def _apply_team_role_resolutions(
    *,
    organization_id: UUID,
    github_org: str,
    unmapped_teams: Sequence[GitHubTeamSnapshot],
    resolutions: Sequence[TeamRoleResolution],
    trusted_users: Mapping[str, int],
    synced_at: datetime,
) -> _UnmappedTeamCounts:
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


def _run_sandbox_matching_for_org(
    *,
    organization_id: UUID,
    team_id: int,
    github: GitHubIntegration,
    github_org: str,
    snapshots: Sequence[GitHubTeamSnapshot],
    unmapped_teams: Sequence[GitHubTeamSnapshot],
    roles: Sequence[OrganizationRole],
    mapped_role_ids: set[UUID],
    existing_mappings: Mapping[str, GitHubMemberMapping],
    force: bool,
    now: datetime,
) -> _OrgSandboxEvaluation:
    member_contexts = build_organization_member_contexts(organization_id=organization_id, roles=roles)
    confirmed_member_ids = {
        row.organization_member_id
        for row in existing_mappings.values()
        if row.organization_member_id is not None
        and row.status in {GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED}
    }
    unlinked_members = [m for m in member_contexts if m.organization_member_id not in confirmed_member_ids]
    unmapped_logins = _collect_candidate_logins(snapshots, existing_mappings=existing_mappings, force=force, now=now)
    if not unmapped_teams and not (unlinked_members and (unmapped_logins or force)):
        return _OrgSandboxEvaluation(proposed_members=0, team_resolutions=(), ran_sandbox=False)

    candidate_roles = build_candidate_role_contexts(
        roles=roles,
        mapped_role_ids=mapped_role_ids,
        member_contexts=member_contexts,
    )
    known_mappings = {
        login: row.organization_member_id
        for login, row in existing_mappings.items()
        if row.organization_member_id is not None
        and row.status in {GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED}
    }
    excluded_logins = frozenset(known_mappings)
    rejected_by_login = {
        login: frozenset(row.rejected_organization_member_ids or ()) for login, row in existing_mappings.items()
    }
    sandbox_result = resolve_github_identity_in_sandbox(
        organization_id=organization_id,
        team_id=team_id,
        github=github,
        github_org=github_org,
        all_teams=snapshots,
        unmapped_teams=unmapped_teams,
        unmapped_logins=unmapped_logins,
        unlinked_members=unlinked_members,
        candidate_roles=candidate_roles,
        known_member_mappings=known_mappings,
        excluded_logins=excluded_logins,
        rejected_by_login=rejected_by_login,
    )
    if sandbox_result is None:
        return _OrgSandboxEvaluation(proposed_members=0, team_resolutions=None, ran_sandbox=False)

    proposed_members = _persist_member_resolutions(
        organization_id=organization_id,
        resolutions=sandbox_result.member_resolutions,
        evaluated_at=now,
    )
    ran_sandbox = bool(unlinked_members or candidate_roles)
    return _OrgSandboxEvaluation(
        proposed_members=proposed_members,
        team_resolutions=sandbox_result.team_resolutions,
        ran_sandbox=ran_sandbox,
    )


def evaluate_and_reconcile_org(
    *,
    organization_id: UUID,
    github_org: str,
    github: GitHubIntegration,
    team_id: int,
    snapshots: Sequence[GitHubTeamSnapshot],
    complete_org_team_list: bool,
    allow_sandbox: bool,
    force: bool,
) -> OrgReconcileCounts:
    """Reconcile external role references and optionally invoke the sandbox matcher."""
    now = timezone.now()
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
    orphaned_references = (
        _orphan_missing_references(organization_id, references, partitioned.claimed_ref_ids, now)
        if complete_org_team_list
        else 0
    )

    sandbox_eval = (
        _run_sandbox_matching_for_org(
            organization_id=organization_id,
            team_id=team_id,
            github=github,
            github_org=github_org,
            snapshots=snapshots,
            unmapped_teams=partitioned.unmapped_teams,
            roles=roles,
            mapped_role_ids={ref.role_id for ref in references if ref.id in partitioned.claimed_ref_ids},
            existing_mappings=existing_mappings,
            force=force,
            now=now,
        )
        if allow_sandbox
        else _OrgSandboxEvaluation(proposed_members=0, team_resolutions=None, ran_sandbox=False)
    )

    trusted_users = trusted_user_id_by_login(organization_id)
    updated_roles = sync_matched_team_references(
        organization_id=organization_id,
        github_org=github_org,
        snapshots=snapshots,
        matched_ref_by_team_id=partitioned.matched_ref_by_team_id,
        trusted_users=trusted_users,
        synced_at=now,
    )
    unmapped_counts = (
        _apply_team_role_resolutions(
            organization_id=organization_id,
            github_org=github_org,
            unmapped_teams=partitioned.unmapped_teams,
            resolutions=sandbox_eval.team_resolutions,
            trusted_users=trusted_users,
            synced_at=now,
        )
        if partitioned.unmapped_teams and sandbox_eval.team_resolutions is not None
        else _UnmappedTeamCounts(created_roles=0, proposed_roles=0)
    )
    return OrgReconcileCounts(
        proposed_members=sandbox_eval.proposed_members,
        created_roles=unmapped_counts.created_roles,
        updated_roles=updated_roles,
        proposed_roles=unmapped_counts.proposed_roles,
        orphaned_references=orphaned_references,
        ran_sandbox=sandbox_eval.ran_sandbox,
    )


def sync_organization_github_identity(
    *,
    organization_id: UUID | str,
    interactive: bool = False,
    force: bool = False,
    allow_sandbox: bool = True,
) -> GitHubIdentitySyncOutcome:
    """Reconcile GitHub member mappings and GitHub team <-> PostHog role mappings for an organization."""
    org_id = _normalize_org_uuid(organization_id)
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

    run_force = force or interactive
    sandbox_permitted = allow_sandbox and (run_force or not is_org_sandbox_on_cooldown(org_id))
    priority = Priority.NORMAL if run_force else Priority.BATCH
    proposed_members = 0
    created_roles = 0
    updated_roles = 0
    proposed_roles = 0
    orphaned_references = 0
    skipped_missing_permission = False
    any_sandbox_ran = False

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
            complete_org_team_list=fetch_result.complete_org_team_list,
            allow_sandbox=sandbox_permitted,
            force=run_force,
        )
        proposed_members += counts.proposed_members
        created_roles += counts.created_roles
        updated_roles += counts.updated_roles
        proposed_roles += counts.proposed_roles
        orphaned_references += counts.orphaned_references
        any_sandbox_ran = any_sandbox_ran or counts.ran_sandbox

    if any_sandbox_ran:
        mark_org_sandbox_evaluated(org_id)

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
    org_id = _normalize_org_uuid(organization_id)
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
    trusted_users = trusted_user_id_by_login(org_id)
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
