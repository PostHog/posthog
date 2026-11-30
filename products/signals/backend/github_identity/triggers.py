from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

import structlog

from posthog.egress.limiter.policies import Priority
from posthog.github.installations import installation_team_ids
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.models import OrganizationMembership, Team, User
from posthog.models.integration import GitHubIntegration

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import ExternalRoleReference
from products.signals.backend.github_identity.contracts import GitHubIdentitySyncOutcome, GitHubMemberMappingRecord
from products.signals.backend.github_identity.lookup import (
    confirm_member_mapping,
    reject_member_mapping,
    upsert_manual_member_mapping,
)
from products.signals.backend.github_identity.oauth_sync import (
    IDENTITY_PAGE_SIZE,
    integration_is_github_organization,
    integration_lacks_members_permission,
    load_live_oauth_identities,
    org_github_integrations,
    seed_verified_oauth_member_mappings,
)
from products.signals.backend.github_identity.sandbox_matcher import GitHubTeamSnapshot, parse_clean_team_logins
from products.signals.backend.github_identity.service import (
    GITHUB_PROVIDER,
    SANDBOX_EVALUATION_COOLDOWN_SECONDS,
    find_matching_external_role_reference,
    is_creating_synced_role,
    is_org_sandbox_on_cooldown,
    sync_matched_team_references,
    trusted_user_id_by_login,
)
from products.signals.backend.models import GitHubMemberMapping

logger = structlog.get_logger(__name__)

ACTIVE_USER_TRIGGER_COOLDOWN_SECONDS = 7 * 24 * 60 * 60
ORG_SYNC_DEBOUNCE_TTL_SECONDS = SANDBOX_EVALUATION_COOLDOWN_SECONDS
ORG_SYNC_DEBOUNCE_COUNTDOWN_SECONDS = 60
FAST_ROLE_RECONCILE_DEBOUNCE_SECONDS = 15
FAST_ROLE_RECONCILE_COUNTDOWN_SECONDS = 5
SYNC_IN_FLIGHT_TTL_SECONDS = 25 * 60


def _normalize_org_id(organization_id: UUID | str) -> UUID:
    return organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))


def _org_sync_debounce_key(organization_id: UUID) -> str:
    return f"signals:github_identity:sync_debounce:{organization_id}"


def _fast_role_reconcile_key(organization_id: UUID) -> str:
    return f"signals:github_identity:fast_role_reconcile:{organization_id}"


def _sync_in_flight_key(organization_id: UUID) -> str:
    return f"signals:github_identity:sync_in_flight:{organization_id}"


def release_org_sync_debounce_lock(organization_id: UUID | str) -> None:
    cache.delete(_org_sync_debounce_key(_normalize_org_id(organization_id)))


def is_org_sync_in_progress(organization_id: UUID | str) -> bool:
    return bool(cache.get(_sync_in_flight_key(_normalize_org_id(organization_id))))


def mark_org_sync_in_progress(organization_id: UUID | str) -> bool:
    return bool(
        cache.add(_sync_in_flight_key(_normalize_org_id(organization_id)), "1", timeout=SYNC_IN_FLIGHT_TTL_SECONDS)
    )


def clear_org_sync_in_progress(organization_id: UUID | str) -> None:
    cache.delete(_sync_in_flight_key(_normalize_org_id(organization_id)))


def enqueue_debounced_organization_github_identity_sync(
    organization_id: UUID | str,
    *,
    reason: str,
) -> bool:
    """Batch automatic sandbox evaluations to at most once per 24 hours per organization."""
    org_id = _normalize_org_id(organization_id)
    if is_org_sandbox_on_cooldown(org_id):
        return False
    lock_key = _org_sync_debounce_key(org_id)
    if not cache.add(lock_key, reason, timeout=ORG_SYNC_DEBOUNCE_TTL_SECONDS):
        return False
    from products.signals.backend.tasks import sync_organization_github_identity_task  # noqa: PLC0415

    try:
        sync_organization_github_identity_task.apply_async(
            kwargs={"organization_id": str(org_id), "force": False, "allow_sandbox": True},
            countdown=ORG_SYNC_DEBOUNCE_COUNTDOWN_SECONDS,
        )
    except Exception:
        cache.delete(lock_key)
        logger.warning(
            "signals.github_identity.enqueue_sync_failed",
            organization_id=str(org_id),
            reason=reason,
            exc_info=True,
        )
        return False
    return True


def enqueue_fast_role_membership_reconcile(
    organization_id: UUID | str,
    *,
    reason: str,
) -> bool:
    """Refresh auto-synced role memberships after a member confirmation without running the sandbox."""
    org_id = _normalize_org_id(organization_id)
    lock_key = _fast_role_reconcile_key(org_id)
    if not cache.add(lock_key, reason, timeout=FAST_ROLE_RECONCILE_DEBOUNCE_SECONDS):
        return False
    from products.signals.backend.tasks import sync_organization_github_identity_task  # noqa: PLC0415

    try:
        sync_organization_github_identity_task.apply_async(
            kwargs={"organization_id": str(org_id), "force": False, "allow_sandbox": False},
            countdown=FAST_ROLE_RECONCILE_COUNTDOWN_SECONDS,
        )
    except Exception:
        cache.delete(lock_key)
        logger.warning(
            "signals.github_identity.enqueue_fast_reconcile_failed",
            organization_id=str(org_id),
            reason=reason,
            exc_info=True,
        )
        return False
    return True


def request_on_demand_organization_github_identity_sync(
    *,
    organization_id: UUID | str,
) -> GitHubIdentitySyncOutcome:
    """Seed OAuth identities immediately and enqueue an on-demand sandbox sync bypassing the 24h cooldown."""
    org_id = _normalize_org_id(organization_id)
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
            sync_queued=False,
        )

    eligible_count = sum(
        1 for record in integrations_by_org.values() if not integration_lacks_members_permission(record)
    )
    skipped_missing = eligible_count < len(integrations_by_org)
    if eligible_count == 0:
        return GitHubIdentitySyncOutcome(
            verified_members=verified_members,
            proposed_members=0,
            created_roles=0,
            updated_roles=0,
            proposed_roles=0,
            orphaned_references=0,
            skipped_missing_members_permission=True,
            sync_queued=False,
        )

    if mark_org_sync_in_progress(org_id):
        from products.signals.backend.tasks import sync_organization_github_identity_task  # noqa: PLC0415

        try:
            sync_organization_github_identity_task.delay(
                organization_id=str(org_id),
                force=True,
                allow_sandbox=True,
            )
        except Exception:
            clear_org_sync_in_progress(org_id)
            raise

    return GitHubIdentitySyncOutcome(
        verified_members=verified_members,
        proposed_members=0,
        created_roles=0,
        updated_roles=0,
        proposed_roles=0,
        orphaned_references=0,
        skipped_missing_members_permission=skipped_missing,
        sync_queued=True,
    )


def _reference_matches_deleted_team(
    ref: ExternalRoleReference,
    *,
    normalized_org: str,
    provider_role_id: str,
    normalized_slug: str,
) -> bool:
    if ref.provider_organization_id.lower() != normalized_org:
        return False
    if ref.provider_role_id == provider_role_id:
        return True
    return (
        not ref.provider_role_id.isdigit()
        and ref.provider_role_slug is not None
        and ref.provider_role_slug.lower() == normalized_slug
    )


def _mark_deleted_github_team_orphaned(
    org_ids: Sequence[UUID],
    *,
    normalized_org: str,
    provider_role_id: str,
    normalized_slug: str,
    orphaned_at: datetime,
) -> None:
    for org_id in org_ids:
        refs = access_control_api.list_external_role_references(organization_id=org_id, provider=GITHUB_PROVIDER)
        matching_ids = [
            ref.id
            for ref in refs
            if _reference_matches_deleted_team(
                ref,
                normalized_org=normalized_org,
                provider_role_id=provider_role_id,
                normalized_slug=normalized_slug,
            )
        ]
        if matching_ids:
            access_control_api.mark_external_role_references_orphaned(
                organization_id=org_id,
                reference_ids=matching_ids,
                orphaned_at=orphaned_at,
            )


def _login_already_mapped_or_proposed(org_id: UUID, login_lc: str) -> bool:
    return GitHubMemberMapping.objects.filter(
        organization_id=org_id,
        github_login__iexact=login_lc,
        status__in=[
            GitHubMemberMapping.Status.VERIFIED,
            GitHubMemberMapping.Status.CONFIRMED,
            GitHubMemberMapping.Status.PROPOSED,
        ],
    ).exists()


def _reconcile_webhook_team_for_org(
    org_id: UUID,
    *,
    normalized_org: str,
    provider_role_id: str,
    normalized_slug: str,
    display_name: str,
    focus_login: str | None,
) -> None:
    seed_verified_oauth_member_mappings(org_id)
    record = org_github_integrations(org_id).get(normalized_org)
    if record is None or integration_lacks_members_permission(record):
        return

    references = [
        ref
        for ref in access_control_api.list_external_role_references(organization_id=org_id, provider=GITHUB_PROVIDER)
        if ref.provider_organization_id.lower() == normalized_org
    ]
    probe = GitHubTeamSnapshot(
        provider_organization_id=normalized_org,
        provider_role_id=provider_role_id,
        slug=normalized_slug,
        name=display_name,
        description="",
        member_logins=(),
    )
    matched_ref = find_matching_external_role_reference(probe, references, set())

    if matched_ref is not None:
        github = GitHubIntegration(record, source="signals_github_identity_webhook", priority=Priority.BATCH)
        members_resp = github.list_team_members(normalized_org, normalized_slug)
        if members_resp.get("success"):
            snapshot = GitHubTeamSnapshot(
                provider_organization_id=normalized_org,
                provider_role_id=provider_role_id,
                slug=normalized_slug,
                name=display_name,
                description="",
                member_logins=parse_clean_team_logins(members_resp.get("logins")),
            )
            sync_matched_team_references(
                organization_id=org_id,
                github_org=normalized_org,
                snapshots=(snapshot,),
                matched_ref_by_team_id={provider_role_id: matched_ref},
                trusted_users=trusted_user_id_by_login(org_id),
                synced_at=timezone.now(),
            )

    needs_sandbox = matched_ref is None or (
        focus_login is not None and not _login_already_mapped_or_proposed(org_id, focus_login)
    )
    if needs_sandbox:
        enqueue_debounced_organization_github_identity_sync(
            org_id,
            reason=f"github_webhook:{normalized_org}/{normalized_slug}",
        )


def handle_github_identity_webhook(
    *,
    installation_id: str,
    action: str,
    github_org_login: str,
    github_team_id: int,
    github_team_slug: str,
    github_team_name: str,
    member_login: str | None = None,
) -> None:
    """Process a GitHub ``team`` or team ``membership`` webhook delivery across linked PostHog organizations."""
    team_ids = installation_team_ids({"installation": {"id": installation_id}})
    if not team_ids:
        return
    org_ids = sorted(
        set(Team.objects.filter(id__in=team_ids).values_list("organization_id", flat=True)),
        key=str,
    )
    if not org_ids:
        return

    normalized_org = github_org_login.strip().lower()
    normalized_slug = github_team_slug.strip().lower()
    provider_role_id = str(github_team_id)

    if action == "deleted":
        _mark_deleted_github_team_orphaned(
            org_ids,
            normalized_org=normalized_org,
            provider_role_id=provider_role_id,
            normalized_slug=normalized_slug,
            orphaned_at=timezone.now(),
        )
        return

    display_name = github_team_name.strip() if github_team_name.strip() else normalized_slug
    focus_login = member_login.strip().lower() if member_login and action == "added" else None
    for org_id in org_ids:
        _reconcile_webhook_team_for_org(
            org_id,
            normalized_org=normalized_org,
            provider_role_id=provider_role_id,
            normalized_slug=normalized_slug,
            display_name=display_name,
            focus_login=focus_login,
        )


def on_posthog_role_created(role_id: UUID, organization_id: UUID) -> None:
    """Trigger debounced GitHub team <-> role evaluation when a new PostHog role is created outside sync."""
    if is_creating_synced_role():
        return
    if not org_github_integrations(organization_id):
        return
    transaction.on_commit(
        lambda: enqueue_debounced_organization_github_identity_sync(organization_id, reason=f"role_created:{role_id}"),
        robust=True,
    )


def maybe_enqueue_member_github_mapping_for_active_user(*, team_id: int, user_id: int) -> bool:
    """Trigger debounced GitHub member resolution when an active user has no GitHub linked."""
    org_id = Team.objects.filter(id=team_id).values_list("organization_id", flat=True).first()
    if org_id is None:
        return False

    has_existing = GitHubMemberMapping.objects.filter(
        organization_id=org_id,
        organization_member__user_id=user_id,
        status__in=[
            GitHubMemberMapping.Status.VERIFIED,
            GitHubMemberMapping.Status.CONFIRMED,
            GitHubMemberMapping.Status.PROPOSED,
        ],
    ).exists()
    if has_existing:
        return False

    if not OrganizationMembership.objects.filter(
        organization_id=org_id, user_id=user_id, user__is_active=True
    ).exists():
        return False
    if load_live_oauth_identities(org_id, user_ids=[user_id]):
        seed_verified_oauth_member_mappings(org_id)
        return False

    if not org_github_integrations(org_id):
        return False

    user_cooldown_key = f"signals:github_identity:active_user_eval:{org_id}:{user_id}"
    if not cache.add(user_cooldown_key, "1", timeout=ACTIVE_USER_TRIGGER_COOLDOWN_SECONDS):
        return False

    return enqueue_debounced_organization_github_identity_sync(org_id, reason=f"active_user:{user_id}")


def confirm_member_mapping_and_enqueue_sync(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    actor_user: User,
    require_self: bool = False,
) -> GitHubMemberMappingRecord:
    record = confirm_member_mapping(
        organization_id=organization_id,
        mapping_id=mapping_id,
        actor_user=actor_user,
        require_self=require_self,
    )
    enqueue_fast_role_membership_reconcile(organization_id, reason="member_mapping_confirmed")
    return record


def reject_member_mapping_and_enqueue_sync(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    actor_user: User,
    require_self: bool = False,
) -> GitHubMemberMappingRecord:
    record = reject_member_mapping(
        organization_id=organization_id,
        mapping_id=mapping_id,
        actor_user=actor_user,
        require_self=require_self,
    )
    enqueue_debounced_organization_github_identity_sync(organization_id, reason="member_mapping_rejected")
    return record


def upsert_manual_member_mapping_and_enqueue_sync(
    *,
    organization_id: UUID | str,
    github_login: str,
    organization_member_id: UUID | str,
    actor_user: User,
) -> GitHubMemberMappingRecord:
    record = upsert_manual_member_mapping(
        organization_id=organization_id,
        github_login=github_login,
        organization_member_id=organization_member_id,
        actor_user=actor_user,
    )
    enqueue_fast_role_membership_reconcile(organization_id, reason="member_mapping_manual")
    return record


def list_organizations_with_github_identity_candidates() -> list[UUID]:
    team_ids: set[int] = set()
    after_id: int | None = None
    while True:
        page = IntegrationManager.github.oauth.list_across_teams(
            CrossTeamFilter(limit=IDENTITY_PAGE_SIZE, after_id=after_id)
        )
        for record in page:
            if integration_is_github_organization(record) and not integration_lacks_members_permission(record):
                team_ids.add(record.team_id)
        if len(page) < IDENTITY_PAGE_SIZE:
            break
        after_id = page[-1].id
    if not team_ids:
        return []
    return sorted(
        set(Team.objects.filter(id__in=team_ids).values_list("organization_id", flat=True)),
        key=str,
    )
