from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS, transaction
from django.utils import timezone

import structlog
from billiard.exceptions import SoftTimeLimitExceeded

from posthog.dataclasses import frozen
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.integrations import CrossTeamFilter, IntegrationManager, IntegrationRecord
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import ExternalRoleReference, RoleSyncMode
from products.signals.backend.github_identity.contracts import GitHubIdentitySyncOutcome, RoleSyncActionMode
from products.signals.backend.github_identity.oauth_sync import (
    github_role_source_lock,
    github_role_source_login,
    github_role_source_transaction,
    integration_lacks_members_permission,
    load_live_oauth_identities,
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
from products.signals.backend.quota import self_driving_quota_gate
from products.signals.backend.temporal.agentic import resolve_acting_user_id_for_team

logger = structlog.get_logger(__name__)

GITHUB_PROVIDER = "github"
SANDBOX_EVALUATION_COOLDOWN_SECONDS = 23 * 60 * 60
UNMATCHED_EVALUATION_COOLDOWN = timedelta(days=7)
_TEAM_PAGE_SIZE = 100
_MAX_TEAM_PAGES = 20


@frozen
class _TeamSnapshotsFetchResult:
    listed_teams: list[GitHubTeamSnapshot]
    snapshots: list[GitHubTeamSnapshot]
    snapshot_started_at: datetime
    complete_org_team_list: bool
    unavailable_rosters: bool
    retry_error: Exception | None = None


@frozen
class _PartitionedTeams:
    claimed_ref_ids: set[UUID]
    matched_ref_by_team_id: dict[str, ExternalRoleReference]


@frozen
class _OrgSandboxEvaluation:
    proposed_members: int = 0
    team_resolutions: Sequence[TeamRoleResolution] = ()
    failed: bool = False


class ExternalRoleSyncUnavailableError(RuntimeError):
    pass


def sandbox_cooldown_cache_key(organization_id: UUID | str, github_org: str) -> str:
    return f"signals:github_identity:sandbox_cooldown:{organization_id}:{github_org}"


def is_org_sandbox_on_cooldown(organization_id: UUID | str, github_org: str) -> bool:
    return bool(cache.get(sandbox_cooldown_cache_key(organization_id, github_org)))


def mark_org_sandbox_evaluated(organization_id: UUID | str, github_org: str) -> None:
    cache.set(sandbox_cooldown_cache_key(organization_id, github_org), "1", timeout=SANDBOX_EVALUATION_COOLDOWN_SECONDS)


def _list_github_org_teams(github: GitHubIntegration, github_org: str) -> tuple[list[GitHubTeamSnapshot], bool]:
    teams: list[GitHubTeamSnapshot] = []
    complete = True
    for page_number in range(1, _MAX_TEAM_PAGES + 1):
        github._wait_for_budget()
        page = github.list_team_page(page=page_number, per_page=_TEAM_PAGE_SIZE)
        parsed = [team for entry in page if (team := _listed_team(github_org, entry)) is not None]
        teams.extend(parsed)
        complete = complete and len(parsed) == len(page)
        if len(page) < _TEAM_PAGE_SIZE:
            return teams, complete
    return teams, False


def _listed_team(github_org: str, entry: object) -> GitHubTeamSnapshot | None:
    if not isinstance(entry, dict):
        return None
    raw_slug, team_id = entry.get("slug"), entry.get("id")
    slug = raw_slug.strip().lower() if isinstance(raw_slug, str) else ""
    if not slug or not isinstance(team_id, int) or team_id <= 0:
        return None
    name = entry.get("name")
    return GitHubTeamSnapshot(
        provider_organization_id=github_org,
        provider_role_id=str(team_id),
        slug=slug,
        name=name.strip() if isinstance(name, str) and name.strip() else slug,
        member_logins=(),
    )


def _read_available_rosters(
    github: GitHubIntegration, teams: Sequence[GitHubTeamSnapshot], processed: dict[str, GitHubTeamSnapshot | None]
) -> Exception | None:
    retry = None
    try:
        for team in teams:
            if team.provider_role_id in processed:
                continue
            github._wait_for_budget()
            try:
                roster = github.list_team_members_by_id(int(team.provider_role_id))
                if not roster.get("success"):
                    raise GitHubIntegrationError(
                        "Could not read the GitHub team roster.", status_code=roster.get("status_code")
                    )
            except GitHubIntegrationError as error:
                if error.status_code in (403, 404):
                    processed[team.provider_role_id] = None
                else:
                    retry = error
                continue
            processed[team.provider_role_id] = replace(
                team,
                member_logins=parse_clean_team_logins(roster.get("logins")),
                member_ids_by_login=roster["member_ids_by_login"],
            )
    except (GitHubEgressBudgetExhausted, GitHubRateLimitError, SoftTimeLimitExceeded) as error:
        return error
    return retry


def _fetch_github_org_team_snapshots(
    github: GitHubIntegration,
    github_org: str,
    progress_key: str | None = None,
) -> _TeamSnapshotsFetchResult:
    checkpoint = cache.get(progress_key) if progress_key else None
    if checkpoint is None:
        started_at = timezone.now()
        teams, complete = _list_github_org_teams(github, github_org)
        processed: dict[str, GitHubTeamSnapshot | None] = {}
    else:
        started_at, teams, complete, processed = checkpoint
    error = _read_available_rosters(github, teams, processed)
    if progress_key:
        if error is not None:
            cache.set(progress_key, (started_at, teams, complete, processed), timeout=24 * 3600)
        else:
            cache.delete(progress_key)
    return _TeamSnapshotsFetchResult(
        listed_teams=teams,
        snapshots=[s for s in processed.values() if s is not None],
        snapshot_started_at=started_at,
        complete_org_team_list=complete,
        unavailable_rosters=None in processed.values(),
        retry_error=error,
    )


def _persist_member_resolutions(
    *,
    organization_id: UUID,
    resolutions: Sequence[MemberMatchResolution],
    evaluated_at: datetime,
) -> int:
    proposed_count = 0
    for res in resolutions:
        with transaction.atomic():
            row, _ = GitHubMemberMapping.objects.select_for_update().get_or_create(
                organization_id=organization_id,
                github_login__iexact=res.github_login,
                defaults={"github_login": res.github_login},
            )
            if row.status in (GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED):
                continue
            if res.organization_member_id in row.rejected_organization_member_ids:
                continue
            proposed = res.organization_member_id is not None
            row.organization_member_id = res.organization_member_id
            row.status = GitHubMemberMapping.Status.PROPOSED if proposed else GitHubMemberMapping.Status.UNMATCHED
            row.confidence = res.confidence if proposed else 0.0
            row.reason = res.reason if proposed else ""
            row.last_evaluated_at = evaluated_at
            row.save()
            proposed_count += int(proposed)
    return proposed_count


def _has_stable_github_team_id(ref: ExternalRoleReference) -> bool:
    # Older Settings rows used the slug as a placeholder, including when that slug was all digits.
    return (
        ref.provider_role_id.isascii()
        and ref.provider_role_id.isdecimal()
        and (ref.last_synced_at is not None or ref.provider_role_id != ref.provider_role_slug)
    )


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
        if _has_stable_github_team_id(ref) and ref.provider_role_id == team_id_lc:
            return ref
    slug_lc = team.slug.lower()
    for ref in eligible:
        if _has_stable_github_team_id(ref):
            continue
        if ref.provider_role_slug and ref.provider_role_slug.strip().lower() == slug_lc:
            return ref
    return None


def _trusted_user_ids(organization_id: UUID, member_ids_by_login: Mapping[str, int]) -> set[int]:
    account_ids = set(member_ids_by_login.values())
    users_by_account: defaultdict[int, set[int]] = defaultdict(set)
    for identity in load_live_oauth_identities(organization_id, account_ids=account_ids):
        if identity.github_user_id is not None and identity.github_user_id in account_ids:
            users_by_account[identity.github_user_id].add(identity.membership.user_id)

    approved = GitHubMemberMapping.objects.select_for_update(of=("self",)).filter(
        status=GitHubMemberMapping.Status.CONFIRMED,
        role_sync_approved_by__isnull=False,
        organization_id=organization_id,
        organization_member__organization_id=organization_id,
        organization_member__user__is_active=True,
        github_user_id__in=account_ids.difference(users_by_account),
    )
    for account_id, user_id in approved.values_list("github_user_id", "organization_member__user_id"):
        if account_id is not None:
            users_by_account[account_id].add(user_id)
    return {user_id for users in users_by_account.values() if len(users) == 1 for user_id in users}


def _partition_teams_by_reference(
    snapshots: Sequence[GitHubTeamSnapshot],
    references: Sequence[ExternalRoleReference],
) -> _PartitionedTeams:
    claimed_ref_ids: set[UUID] = set()
    matched_ref_by_team_id: dict[str, ExternalRoleReference] = {}
    for team in snapshots:
        ref = find_matching_external_role_reference(team, references, claimed_ref_ids)
        if ref is not None:
            claimed_ref_ids.add(ref.id)
            matched_ref_by_team_id[team.provider_role_id] = ref
    return _PartitionedTeams(
        claimed_ref_ids=claimed_ref_ids,
        matched_ref_by_team_id=matched_ref_by_team_id,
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


def _roster_source_is_current(source: IntegrationRecord, github_org: str, *, require_active_project: bool) -> bool:
    if (
        require_active_project
        and Team.objects.using(DEFAULT_DB_ALIAS).filter(pk=source.team_id, project__is_pending_deletion=True).exists()
    ):
        return False
    # Listing reads current installation metadata even when the credentials service caches individual records.
    rows = IntegrationManager.github.oauth.list_across_teams(
        CrossTeamFilter(team_ids=(source.team_id,), external_id=source.integration_id, use_primary=True)
    )
    return any(row.id == source.id and github_role_source_login(row) == github_org for row in rows)


def sync_matched_team_reference(
    *,
    organization_id: UUID,
    team: GitHubTeamSnapshot,
    reference: ExternalRoleReference,
    source: IntegrationRecord,
    synced_at: datetime,
) -> bool:
    reactivating = reference.sync_mode == RoleSyncMode.AUTO and reference.orphaned_at is not None
    with (
        github_role_source_lock(organization_id, team.provider_organization_id) if reactivating else nullcontext(),
        github_role_source_transaction(organization_id, team.provider_organization_id),
    ):
        if not _roster_source_is_current(source, team.provider_organization_id, require_active_project=reactivating):
            return False
        return access_control_api.refresh_external_role_reference(
            organization_id=organization_id,
            reference=reference,
            provider_role_id=team.provider_role_id,
            provider_role_slug=team.slug,
            provider_role_name=team.name,
            desired_user_ids=_trusted_user_ids(organization_id, team.member_ids_by_login),
            synced_at=synced_at,
        )


def _propose_team_roles(
    *,
    organization_id: UUID,
    unmapped_teams: Sequence[GitHubTeamSnapshot],
    resolutions: Sequence[TeamRoleResolution],
    synced_at: datetime,
) -> int:
    teams = {team.slug: team for team in unmapped_teams}
    proposals = 0
    for resolution in resolutions:
        team = teams[resolution.slug]
        if access_control_api.propose_external_role_reference(
            organization_id=organization_id,
            role_id=resolution.matched_role_id,
            provider=GITHUB_PROVIDER,
            provider_organization_id=team.provider_organization_id,
            provider_role_id=team.provider_role_id,
            provider_role_slug=team.slug,
            provider_role_name=team.name,
            match_reason=resolution.reason,
            synced_at=synced_at,
        ):
            proposals += 1
    return proposals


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
    mapped_role_ids: set[UUID],
    force: bool,
    now: datetime,
) -> _OrgSandboxEvaluation:
    team = (
        Team.objects.select_related("organization")
        .filter(pk=team_id, organization_id=organization_id, organization__is_ai_data_processing_approved=True)
        .first()
    )
    if team is None or self_driving_quota_gate(team).enforced:
        return _OrgSandboxEvaluation()

    user_id = resolve_acting_user_id_for_team(team_id, github=github)
    if user_id is None:
        logger.warning("signals.github_identity.missing_sandbox_user", team_id=team_id)
        return _OrgSandboxEvaluation(failed=True)
    roles = access_control_api.list_organization_roles(organization_id=organization_id)
    existing_mappings = {
        row.github_login.lower(): row for row in GitHubMemberMapping.objects.filter(organization_id=organization_id)
    }
    member_contexts = build_organization_member_contexts(organization=team.organization, user_id=user_id, roles=roles)
    visible_member_ids = frozenset(member.organization_member_id for member in member_contexts)
    known_mappings = {
        login: row.organization_member_id
        for login, row in existing_mappings.items()
        if row.organization_member_id is not None
        and row.status in {GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED}
    }
    confirmed_member_ids = set(known_mappings.values())
    unlinked_members = [m for m in member_contexts if m.organization_member_id not in confirmed_member_ids]
    unmapped_logins = _collect_candidate_logins(snapshots, existing_mappings=existing_mappings, force=force, now=now)
    if not unmapped_teams and not (unlinked_members and (unmapped_logins or force)):
        return _OrgSandboxEvaluation()

    candidate_roles = build_candidate_role_contexts(
        roles=roles,
        mapped_role_ids=mapped_role_ids,
        member_contexts=member_contexts,
    )
    excluded_logins = frozenset(known_mappings)
    rejected_by_login = {
        login: visible_member_ids.intersection(row.rejected_organization_member_ids or ())
        for login, row in existing_mappings.items()
    }
    if not unlinked_members and not candidate_roles:
        return _OrgSandboxEvaluation()
    mark_org_sandbox_evaluated(organization_id, github_org)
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
        known_member_mappings={
            login: member for login, member in known_mappings.items() if member in visible_member_ids
        },
        excluded_logins=excluded_logins,
        rejected_by_login=rejected_by_login,
    )
    if sandbox_result is None:
        return _OrgSandboxEvaluation(failed=True)

    proposed_members = _persist_member_resolutions(
        organization_id=organization_id,
        resolutions=sandbox_result.member_resolutions,
        evaluated_at=now,
    )
    return _OrgSandboxEvaluation(
        proposed_members=proposed_members,
        team_resolutions=sandbox_result.team_resolutions,
    )


def evaluate_and_reconcile_org(
    *,
    organization_id: UUID,
    github_org: str,
    verified_members: int,
    github: GitHubIntegration,
    source: IntegrationRecord,
    snapshots: Sequence[GitHubTeamSnapshot],
    listed_teams: Sequence[GitHubTeamSnapshot],
    complete_org_team_list: bool,
    snapshot_started_at: datetime,
    allow_sandbox: bool,
    force: bool,
) -> GitHubIdentitySyncOutcome:
    """Reconcile external role references and optionally invoke the sandbox matcher."""
    now = snapshot_started_at
    references = access_control_api.list_external_role_references(
        organization_id=organization_id, provider=GITHUB_PROVIDER, provider_organization_id=github_org
    )
    partitioned = _partition_teams_by_reference(listed_teams, references)
    unmapped_teams = [team for team in snapshots if team.provider_role_id not in partitioned.matched_ref_by_team_id]
    orphaned_references = (
        _orphan_missing_references(organization_id, references, partitioned.claimed_ref_ids, now)
        if complete_org_team_list
        else 0
    )

    sandbox_eval = (
        _run_sandbox_matching_for_org(
            organization_id=organization_id,
            team_id=source.team_id,
            github=github,
            github_org=github_org,
            snapshots=snapshots,
            unmapped_teams=unmapped_teams,
            mapped_role_ids={ref.role_id for ref in references if ref.id in partitioned.claimed_ref_ids},
            force=force,
            now=now,
        )
        if allow_sandbox
        else _OrgSandboxEvaluation()
    )

    moved_slugs = {
        ref.provider_role_id: team.slug
        for team in listed_teams
        if (ref := partitioned.matched_ref_by_team_id.get(team.provider_role_id))
        and _has_stable_github_team_id(ref)
        and ref.provider_role_slug != team.slug
    }
    if moved_slugs:
        access_control_api.refresh_moved_external_role_slugs(
            organization_id=organization_id,
            provider=GITHUB_PROVIDER,
            provider_organization_id=github_org,
            slugs_by_provider_role_id=moved_slugs,
            synced_at=now,
        )
    updated_roles = sum(
        sync_matched_team_reference(
            organization_id=organization_id, team=team, reference=ref, source=source, synced_at=now
        )
        for team in snapshots
        if (ref := partitioned.matched_ref_by_team_id.get(team.provider_role_id)) is not None
    )
    proposed_roles = _propose_team_roles(
        organization_id=organization_id,
        unmapped_teams=unmapped_teams,
        resolutions=sandbox_eval.team_resolutions,
        synced_at=now,
    )
    return GitHubIdentitySyncOutcome(
        verified_members=verified_members,
        proposed_members=sandbox_eval.proposed_members,
        updated_roles=updated_roles,
        proposed_roles=proposed_roles,
        orphaned_references=orphaned_references,
        matcher_failed=sandbox_eval.failed,
    )


def sync_organization_github_identity(
    *,
    organization_id: UUID | str,
    github_org_login: str,
    progress_key: str | None = None,
    force: bool = False,
    allow_sandbox: bool = True,
) -> GitHubIdentitySyncOutcome:
    org_id = UUID(str(organization_id))
    verified_members = seed_verified_oauth_member_mappings(org_id)
    record = org_github_integrations(org_id).get(github_org_login)
    if record is None or integration_lacks_members_permission(record):
        return GitHubIdentitySyncOutcome(verified_members=verified_members, skipped_missing_members_permission=True)
    github = GitHubIntegration(
        record, source="signals_github_identity", priority=Priority.NORMAL if force else Priority.BATCH
    )
    fetched = _fetch_github_org_team_snapshots(github, github_org_login, progress_key)
    result = evaluate_and_reconcile_org(
        organization_id=org_id,
        github_org=github_org_login,
        github=github,
        source=record,
        verified_members=verified_members,
        snapshots=fetched.snapshots,
        listed_teams=fetched.listed_teams,
        complete_org_team_list=fetched.complete_org_team_list,
        snapshot_started_at=fetched.snapshot_started_at,
        force=force,
        allow_sandbox=allow_sandbox
        and fetched.retry_error is None
        and (force or not is_org_sandbox_on_cooldown(org_id, github_org_login)),
    )
    if fetched.retry_error is not None:
        raise fetched.retry_error
    return replace(result, skipped_missing_members_permission=fetched.unavailable_rosters)


def _require_github_role_source(org_id: UUID, github_org: str) -> IntegrationRecord:
    record = org_github_integrations(org_id, exclude_pending_projects=True).get(github_org)
    if record is None or integration_lacks_members_permission(record):
        raise ExternalRoleSyncUnavailableError(
            "No connected GitHub installation with organization Members: Read permission was found for this team."
        )
    return record


def _fetch_reference_roster(
    org_id: UUID,
    ref: ExternalRoleReference,
) -> tuple[IntegrationRecord, Mapping[str, int]]:
    if ref.provider != GITHUB_PROVIDER:
        raise ExternalRoleSyncUnavailableError("Only GitHub external role references support automatic roster sync.")
    if ref.orphaned_at is not None:
        raise ExternalRoleSyncUnavailableError("This GitHub team was deleted on GitHub and cannot be synced.")

    github_org = ref.provider_organization_id.strip().lower()
    if not _has_stable_github_team_id(ref):
        raise ExternalRoleSyncUnavailableError("Refresh GitHub teams to sync this team by its numeric ID.")

    record = _require_github_role_source(org_id, github_org)
    seed_verified_oauth_member_mappings(org_id)
    github = GitHubIntegration(record, source="signals_github_identity", priority=Priority.NORMAL)
    members_resp = github.list_team_members_by_id(int(ref.provider_role_id))
    if not members_resp.get("success"):
        raise ExternalRoleSyncUnavailableError(
            "Could not read the GitHub team roster. Check that the GitHub App has organization Members: Read permission."
        )
    return record, members_resp["member_ids_by_login"]


def apply_role_external_reference_sync(
    *,
    organization_id: UUID | str,
    reference_id: UUID | str,
    updated_at: datetime,
    mode: RoleSyncActionMode,
) -> ExternalRoleReference:
    """Apply an admin-chosen sync mode (``once``, ``auto``, or ``manual``) to an external role reference."""
    org_id = UUID(str(organization_id))
    ref_id = UUID(str(reference_id))
    ref = access_control_api.get_external_role_reference(organization_id=org_id, reference_id=ref_id)

    if ref.updated_at != updated_at:
        raise access_control_api.ExternalRoleSyncConflictError()

    if mode == RoleSyncActionMode.MANUAL:
        return access_control_api.set_external_role_sync(
            organization_id=org_id, reference=ref, sync_mode=RoleSyncMode.MANUAL, desired_user_ids=None, synced_at=None
        )

    source, roster = _fetch_reference_roster(org_id, ref)
    github_org = ref.provider_organization_id.strip().lower()
    with (
        github_role_source_lock(org_id, github_org) if mode == RoleSyncActionMode.AUTO else nullcontext(),
        github_role_source_transaction(org_id, github_org),
    ):
        if not _roster_source_is_current(source, github_org, require_active_project=True):
            raise ExternalRoleSyncUnavailableError("The GitHub installation changed while its team roster was syncing.")
        return access_control_api.set_external_role_sync(
            organization_id=org_id,
            reference=ref,
            sync_mode=RoleSyncMode.AUTO if mode == RoleSyncActionMode.AUTO else RoleSyncMode.MANUAL,
            desired_user_ids=_trusted_user_ids(org_id, roster),
            synced_at=timezone.now(),
        )
