from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from django.core.cache import cache
from django.utils import timezone

import structlog

from posthog.egress.limiter.policies import Priority
from posthog.github.installations import installation_team_ids
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.models import Team
from posthog.models.integration import GitHubIntegration

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import ExternalRoleReference
from products.signals.backend.github_identity.contracts import GitHubIdentitySyncOutcome
from products.signals.backend.github_identity.oauth_sync import (
    IDENTITY_PAGE_SIZE,
    integration_is_github_organization,
    integration_lacks_members_permission,
    org_github_integrations,
    seed_verified_oauth_member_mappings,
)
from products.signals.backend.github_identity.sandbox_matcher import GitHubTeamSnapshot
from products.signals.backend.github_identity.service import (
    GITHUB_PROVIDER,
    SANDBOX_EVALUATION_COOLDOWN_SECONDS,
    find_matching_external_role_reference,
    is_org_sandbox_on_cooldown,
    sync_matched_team_reference,
)
from products.signals.backend.models import GitHubMemberMapping

logger = structlog.get_logger(__name__)

ORG_SYNC_DEBOUNCE_TTL_SECONDS = SANDBOX_EVALUATION_COOLDOWN_SECONDS
ORG_SYNC_DEBOUNCE_COUNTDOWN_SECONDS = 60
FAST_ROLE_RECONCILE_DEBOUNCE_SECONDS = 15
FAST_ROLE_RECONCILE_COUNTDOWN_SECONDS = 5
SYNC_IN_FLIGHT_TTL_SECONDS = 25 * 60


def _org_sync_debounce_key(organization_id: UUID | str) -> str:
    return f"signals:github_identity:sync_debounce:{organization_id}"


def _sync_in_flight_key(organization_id: UUID | str) -> str:
    return f"signals:github_identity:sync_in_flight:{organization_id}"


def release_org_sync_debounce_lock(organization_id: UUID | str) -> None:
    cache.delete(_org_sync_debounce_key(organization_id))


def is_org_sync_in_progress(organization_id: UUID | str) -> bool:
    return bool(cache.get(_sync_in_flight_key(organization_id)))


def mark_org_sync_in_progress(organization_id: UUID | str) -> bool:
    return bool(cache.add(_sync_in_flight_key(organization_id), "1", timeout=SYNC_IN_FLIGHT_TTL_SECONDS))


def clear_org_sync_in_progress(organization_id: UUID | str) -> None:
    cache.delete(_sync_in_flight_key(organization_id))


def enqueue_github_identity_sync(organization_id: UUID, *, allow_sandbox: bool, reason: str) -> bool:
    if allow_sandbox:
        if is_org_sandbox_on_cooldown(organization_id):
            return False
        key = _org_sync_debounce_key(organization_id)
        timeout = ORG_SYNC_DEBOUNCE_TTL_SECONDS
        countdown = ORG_SYNC_DEBOUNCE_COUNTDOWN_SECONDS
    else:
        key = f"signals:github_identity:fast_role_reconcile:{organization_id}"
        timeout = FAST_ROLE_RECONCILE_DEBOUNCE_SECONDS
        countdown = FAST_ROLE_RECONCILE_COUNTDOWN_SECONDS

    if not cache.add(key, reason, timeout=timeout):
        return False

    from products.signals.backend.tasks import sync_organization_github_identity_task  # noqa: PLC0415

    try:
        sync_organization_github_identity_task.apply_async(
            kwargs={"organization_id": str(organization_id), "force": False, "allow_sandbox": allow_sandbox},
            countdown=countdown,
        )
    except Exception:
        cache.delete(key)
        logger.exception(
            "signals.github_identity.enqueue_sync_failed", organization_id=str(organization_id), reason=reason
        )
        return False
    return True


def request_on_demand_organization_github_identity_sync(
    *,
    organization_id: UUID | str,
) -> GitHubIdentitySyncOutcome:
    """Seed OAuth identities immediately and enqueue an on-demand sandbox sync bypassing the 24h cooldown."""
    org_id = UUID(str(organization_id))
    verified_members = seed_verified_oauth_member_mappings(org_id)
    integrations_by_org = org_github_integrations(org_id)
    eligible_count = sum(
        1 for record in integrations_by_org.values() if not integration_lacks_members_permission(record)
    )
    skipped_missing = eligible_count < len(integrations_by_org)
    if eligible_count and mark_org_sync_in_progress(org_id):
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
        skipped_missing_members_permission=skipped_missing,
        sync_queued=bool(eligible_count),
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
        member_logins=(),
    )
    matched_ref = find_matching_external_role_reference(probe, references, set())

    if matched_ref is not None:
        github = GitHubIntegration(record, source="signals_github_identity_webhook", priority=Priority.BATCH)
        snapshot_started_at = timezone.now()
        members_resp = github.list_team_members_by_id(int(provider_role_id))
        if members_resp.get("success"):
            sync_matched_team_reference(
                organization_id=org_id,
                team=replace(probe, member_ids_by_login=members_resp["member_ids_by_login"]),
                reference=matched_ref,
                synced_at=snapshot_started_at,
            )

    needs_sandbox = matched_ref is None or (
        focus_login is not None and not _login_already_mapped_or_proposed(org_id, focus_login)
    )
    if needs_sandbox:
        enqueue_github_identity_sync(
            org_id,
            allow_sandbox=True,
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
