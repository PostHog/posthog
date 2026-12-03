from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, TextField
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce, Lower
from django.utils import timezone

from social_django.models import UserSocialAuth

from posthog.dataclasses import frozen
from posthog.integrations import SOURCE_MARKER_CONFIG_KEY, AuthType, CrossTeamFilter, IntegrationManager
from posthog.integrations.contracts import IntegrationRecord
from posthog.models import OrganizationMembership, Team
from posthog.models.user_integration import NEEDS_REAUTHORIZATION_Q, UserIntegration
from posthog.redis import get_client

from products.access_control.backend.facade.api import ExternalRoleSyncConflictError, has_active_external_role_source
from products.signals.backend.models import GitHubMemberMapping

IDENTITY_PAGE_SIZE = 500


@frozen
class LiveOAuthMemberIdentity:
    membership: OrganizationMembership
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


def org_github_integrations(organization_id: UUID, *, exclude_id: int | None = None) -> dict[str, IntegrationRecord]:
    team_ids = tuple(Team.objects.filter(organization_id=organization_id).values_list("id", flat=True))
    if not team_ids:
        return {}
    by_github_org: dict[str, IntegrationRecord] = {}
    for record in IntegrationManager.github.oauth.list_across_teams(CrossTeamFilter(team_ids=team_ids)):
        if record.id == exclude_id or not integration_is_github_organization(record):
            continue
        org_login = str(record.config["account"]["name"]).strip().lower()
        existing = by_github_org.get(org_login)
        if existing is None or (
            integration_lacks_members_permission(existing) and not integration_lacks_members_permission(record)
        ):
            by_github_org[org_login] = record
    return by_github_org


class GitHubRoleSourceBusy(ExternalRoleSyncConflictError):
    def __init__(self) -> None:
        super().__init__("Another change to this GitHub role source is in progress. Try again shortly.")


@contextmanager
def github_role_source_lock(organization_id: UUID, github_org: str) -> Iterator[None]:
    lock = get_client().lock(
        f"signals:github_identity:source:{organization_id}:{github_org}", timeout=30 * 60, blocking=False
    )
    if not lock.acquire():
        raise GitHubRoleSourceBusy()
    try:
        yield
    finally:
        lock.release()


@contextmanager
def guard_github_role_source_disconnect(organization_id: UUID, record: IntegrationRecord) -> Iterator[bool]:
    if (
        record.kind != "github"
        or record.auth_type != AuthType.OAUTH
        or SOURCE_MARKER_CONFIG_KEY in record.config
        or not integration_is_github_organization(record)
        or integration_lacks_members_permission(record)
    ):
        yield False
        return
    github_org = str(record.config["account"]["name"]).strip().lower()
    # The first AUTO approval and every disconnect check the same source while holding this lock.
    with github_role_source_lock(organization_id, github_org):
        if not has_active_external_role_source(
            organization_id=organization_id, provider="github", provider_organization_id=github_org
        ):
            yield False
            return
        alternative = org_github_integrations(organization_id, exclude_id=record.id).get(github_org)
        yield alternative is None or integration_lacks_members_permission(alternative)


def load_live_oauth_identities(
    organization_id: UUID,
    *,
    user_ids: Collection[int] | None = None,
    logins: frozenset[str] | None = None,
    account_ids: set[int] | None = None,
) -> list[LiveOAuthMemberIdentity]:
    members = OrganizationMembership.objects.filter(organization_id=organization_id, user__is_active=True)
    if user_ids is not None:
        members = members.filter(user_id__in=user_ids)
    personal = (
        UserIntegration.objects.filter(kind=UserIntegration.IntegrationKind.GITHUB)
        .exclude(NEEDS_REAUTHORIZATION_Q)
        .exclude(sensitive_config={})
        .annotate(
            login=Lower(KeyTextTransform("login", KeyTransform("github_user", "config"))),
            account_id=KeyTextTransform("id", KeyTransform("github_user", "config")),
        )
        .order_by(F("config__identity_verified_at").desc(nulls_last=True), "-created_at", "-pk")
    )
    social = (
        UserSocialAuth.objects.filter(provider="github")
        .annotate(
            login=Lower(KeyTextTransform("login", "extra_data")),
            account_id=Coalesce(KeyTextTransform("id", "extra_data"), "uid", output_field=TextField()),
        )
        .order_by("pk")
    )
    if logins is not None or account_ids is not None:
        candidate = (
            Q(login__in=logins)
            if logins is not None
            else Q(account_id__in=[str(account_id) for account_id in account_ids or ()])
        )
        members = members.filter(
            Exists(personal.filter(candidate, user_id=OuterRef("user_id")))
            | Exists(social.filter(candidate, user_id=OuterRef("user_id")))
        )

    members_by_user = {m.user_id: m for m in members.select_related("user").order_by("user_id")}
    by_user: dict[int, LiveOAuthMemberIdentity] = {}
    for source in (personal, social):
        for user_id, login, account_id in source.filter(user_id__in=members_by_user).values_list(
            "user_id", "login", "account_id"
        ):
            if not login or user_id in by_user:
                continue
            by_user[user_id] = LiveOAuthMemberIdentity(
                membership=members_by_user[user_id],
                github_login=login,
                github_user_id=int(account_id) if account_id and account_id.isdecimal() else None,
            )
    return list(by_user.values())


def _unique_logins(identities: Iterable[LiveOAuthMemberIdentity]) -> dict[str, LiveOAuthMemberIdentity]:
    unique: dict[str, LiveOAuthMemberIdentity] = {}
    ambiguous: set[str] = set()
    for identity in identities:
        login = identity.github_login
        if login in unique:
            ambiguous.add(login)
        unique[login] = identity
    return {login: identity for login, identity in unique.items() if login not in ambiguous}


def find_live_oauth_identities_for_logins(
    organization_id: UUID, logins_lower: frozenset[str]
) -> dict[str, LiveOAuthMemberIdentity]:
    identities = load_live_oauth_identities(organization_id, logins=logins_lower)
    return _unique_logins(identity for identity in identities if identity.github_login in logins_lower)


def seed_verified_oauth_member_mappings(organization_id: UUID) -> int:
    verified = _unique_logins(load_live_oauth_identities(organization_id))
    evaluated_at = timezone.now()
    with transaction.atomic():
        rows = list(GitHubMemberMapping.objects.select_for_update().filter(organization_id=organization_id))
        by_login = {row.github_login.lower(): row for row in rows}
        renames = {
            row.github_user_id: row
            for row in rows
            if row.status == GitHubMemberMapping.Status.VERIFIED
            and row.github_user_id is not None
            and row.github_login.lower() not in verified
        }
        kept = []
        for login, identity in verified.items():
            row = by_login.get(login)
            if row is None and identity.github_user_id is not None:
                row = renames.pop(identity.github_user_id, None)
            if row is None:
                row, _ = GitHubMemberMapping.objects.select_for_update().get_or_create(
                    organization_id=organization_id,
                    github_login=login,
                )
            if (
                row.status == GitHubMemberMapping.Status.CONFIRMED
                and row.role_sync_approved_by_id is not None
                and row.github_user_id is not None
            ):
                if row.github_user_id != identity.github_user_id:
                    # A new owner of the previous username cannot replace the original account's approval.
                    continue
                if row.organization_member_id == identity.membership.id:
                    kept.append(row.pk)
                    continue
            if (
                row.github_login != login
                or row.status != GitHubMemberMapping.Status.VERIFIED
                or row.organization_member_id != identity.membership.id
                or row.github_user_id != identity.github_user_id
            ):
                row.github_login = login
                row.github_user_id = identity.github_user_id
                row.organization_member = identity.membership
                row.role_sync_approved_by_id = None
                row.status = GitHubMemberMapping.Status.VERIFIED
                row.confidence = 1.0
                row.reason = "Linked via GitHub OAuth."
                row.last_evaluated_at = evaluated_at
                row.save()
            kept.append(row.pk)

        GitHubMemberMapping.objects.filter(
            organization_id=organization_id,
            pk__in=[row.pk for row in rows if row.status == GitHubMemberMapping.Status.VERIFIED],
        ).exclude(pk__in=kept).delete()
    return len(kept)
