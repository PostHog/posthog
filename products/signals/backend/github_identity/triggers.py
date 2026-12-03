from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from time import time
from typing import Literal
from uuid import UUID, uuid4

from django.core.cache import cache
from django.db.models.functions import Lower
from django.utils import timezone

import structlog

from posthog.egress.limiter.policies import Priority
from posthog.github.installations import installation_team_ids
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.models import Team
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration
from posthog.redis import get_client

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import ExternalRoleReference
from products.signals.backend.github_identity.contracts import GitHubIdentitySyncDispatch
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
    find_matching_external_role_reference,
    is_org_sandbox_on_cooldown,
    sync_matched_team_reference,
)
from products.signals.backend.models import GitHubMemberMapping

logger = structlog.get_logger(__name__)

SYNC_TIMEOUT = 30 * 60
STATUS_TTL = 2 * 24 * 60 * 60
SyncStatus = Literal["idle", "running", "succeeded", "failed"]


class GitHubIdentitySyncBusy(Exception):
    pass


@contextmanager
def org_sync_lock(organization_id: str) -> Iterator[None]:
    lock = get_client().lock(
        f"signals:github_identity:execution:{organization_id}", timeout=SYNC_TIMEOUT, blocking=False
    )
    if not lock.acquire():
        raise GitHubIdentitySyncBusy()
    try:
        yield
    finally:
        lock.release()


def get_org_sync_status(organization_id: UUID | str) -> SyncStatus:
    jobs = cache.get(f"signals:github_identity:latest:{organization_id}")
    if not jobs:
        return "idle"
    states = cache.get_many(jobs)
    if "running" in states.values():
        return "running"
    return "succeeded" if all(states.get(job) == "succeeded" for job in jobs) else "failed"


def set_sync_job_status(job: str | None, state: SyncStatus, timeout: int = SYNC_TIMEOUT) -> None:
    if job:
        cache.set(job, state, timeout=timeout if state == "running" else STATUS_TTL)


def _enqueue_sync(
    organization_id: UUID,
    github_org: str,
    *,
    allow_sandbox: bool,
    countdown: int,
    job: str | None = None,
    team_id: str | None = None,
) -> bool:
    from products.signals.backend.tasks import sync_organization_github_identity_task  # noqa: PLC0415

    task_id = str(uuid4())
    debounce = None
    if not job:
        scope = team_id or ("discovery" if allow_sandbox else "rosters")
        debounce = f"signals:github_identity:queued:{organization_id}:{github_org}:{scope}"
        if not cache.add(debounce, task_id, timeout=SYNC_TIMEOUT):
            return False
    try:
        sync_organization_github_identity_task.apply_async(
            kwargs={
                "organization_id": str(organization_id),
                "github_org": github_org,
                "allow_sandbox": allow_sandbox,
                "job": job,
                "debounce": debounce,
                "team_id": team_id,
            },
            countdown=countdown,
            task_id=task_id,
        )
    except Exception:
        if debounce:
            cache.delete(debounce)
        set_sync_job_status(job, "failed")
        raise
    return True


def enqueue_github_identity_sync(
    organization_id: UUID, *, allow_sandbox: bool, reason: str, countdown: int | None = None
) -> bool:
    queued = False
    for github_org, record in org_github_integrations(organization_id).items():
        if integration_lacks_members_permission(record):
            continue
        if allow_sandbox and reason != "daily" and is_org_sandbox_on_cooldown(organization_id, github_org):
            continue
        if _enqueue_sync(
            organization_id,
            github_org,
            allow_sandbox=allow_sandbox,
            countdown=countdown if countdown is not None else (60 if allow_sandbox else 5),
        ):
            queued = True
    return queued


class GitHubIdentitySyncThrottled(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__("A GitHub team sync was requested recently.")


def request_on_demand_organization_github_identity_sync(*, organization_id: UUID | str) -> GitHubIdentitySyncDispatch:
    org_id = UUID(str(organization_id))
    # Admission precedes installation enumeration. OAuth identity seeding happens in the worker.
    dispatch = get_client().lock(f"signals:github_identity:dispatch:{org_id}", timeout=SYNC_TIMEOUT, blocking=False)
    if not dispatch.acquire():
        return GitHubIdentitySyncDispatch(sync_queued=True)
    try:
        if get_org_sync_status(org_id) == "running":
            return GitHubIdentitySyncDispatch(sync_queued=True)
        cooldown = f"signals:github_identity:manual_cooldown:{org_id}"
        now = int(time())
        if not cache.add(cooldown, now + 60, timeout=60):
            raise GitHubIdentitySyncThrottled(max(1, int(cache.get(cooldown, now + 1)) - now))
        records = org_github_integrations(org_id)
        providers = [
            provider for provider, record in records.items() if not integration_lacks_members_permission(record)
        ]
        jobs = {provider: f"signals:github_identity:job:{uuid4()}" for provider in providers}
        for job in jobs.values():
            set_sync_job_status(job, "running")
        cache.set(f"signals:github_identity:latest:{org_id}", list(jobs.values()), timeout=STATUS_TTL)
        for provider, job in jobs.items():
            try:
                _enqueue_sync(org_id, provider, allow_sandbox=True, countdown=0, job=job)
            except Exception:
                logger.exception(
                    "signals.github_identity.manual_dispatch_failed", organization_id=str(org_id), provider=provider
                )
    finally:
        dispatch.release()
    return GitHubIdentitySyncDispatch(
        skipped_missing_members_permission=len(providers) < len(records),
        sync_queued=bool(jobs),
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


def revoke_disconnected_github_roles(org_id: UUID, github_org: str) -> None:
    checked_at = timezone.now()
    record = org_github_integrations(org_id).get(github_org)
    if record is not None and not integration_lacks_members_permission(record):
        return
    refs = access_control_api.list_external_role_references(organization_id=org_id, provider=GITHUB_PROVIDER)
    access_control_api.mark_external_role_references_orphaned(
        organization_id=org_id,
        reference_ids=[ref.id for ref in refs if ref.provider_organization_id.lower() == github_org],
        orphaned_at=checked_at,
    )


def _team_event_key(org_id: UUID | str, github_org: str, team_id: str) -> str:
    return f"signals:github_identity:team_event:{org_id}:{github_org}:{team_id}"


def reconcile_webhook_team(org_id: UUID, *, normalized_org: str, provider_role_id: str) -> None:
    event = cache.get(_team_event_key(org_id, normalized_org, provider_role_id))
    if event is None:
        enqueue_github_identity_sync(org_id, allow_sandbox=False, reason="expired_team_event")
        return
    normalized_slug, display_name = event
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

    needs_sandbox = matched_ref is None
    if matched_ref is not None:
        github = GitHubIntegration(record, source="signals_github_identity_webhook", priority=Priority.BATCH)
        snapshot_started_at = timezone.now()
        github._wait_for_budget()
        members = github.list_team_members_by_id(int(provider_role_id))
        if not members.get("success"):
            if members.get("status_code") in (403, 404):
                return
            raise GitHubIntegrationError(
                "Could not read the GitHub team roster.", status_code=members.get("status_code")
            )
        roster = members["member_ids_by_login"]
        if not sync_matched_team_reference(
            organization_id=org_id,
            team=replace(probe, member_ids_by_login=roster),
            reference=matched_ref,
            synced_at=snapshot_started_at,
        ):
            raise GitHubIntegrationError("The team mapping changed while its GitHub roster was being fetched.")
        mapped_logins = (
            GitHubMemberMapping.objects.filter(
                organization_id=org_id,
                status__in=[
                    GitHubMemberMapping.Status.VERIFIED,
                    GitHubMemberMapping.Status.CONFIRMED,
                    GitHubMemberMapping.Status.PROPOSED,
                ],
            )
            .annotate(login=Lower("github_login"))
            .filter(login__in=roster)
            .values_list("login", flat=True)
        )
        needs_sandbox = bool(set(roster).difference(mapped_logins))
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
    for org_id in org_ids:
        cache.set(
            _team_event_key(org_id, normalized_org, provider_role_id),
            (normalized_slug, display_name),
            timeout=STATUS_TTL,
        )
        _enqueue_sync(org_id, normalized_org, allow_sandbox=False, countdown=5, team_id=provider_role_id)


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
