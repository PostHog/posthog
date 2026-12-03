from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Sequence
from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Case, Q, QuerySet, Value, When
from django.db.models.functions import Concat, Lower
from django.utils import timezone

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.models.integration import GitHubIntegration
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.paging import Page, PageRequest
from posthog.queryset_paging import select_page

from products.access_control.backend.facade.api import list_external_role_references
from products.access_control.backend.facade.contracts import ExternalRoleReference, RoleSyncMode
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action
from products.signals.backend.github_identity.contracts import (
    GitHubMemberMappingRecord,
    GitHubMemberMappingStatus,
    IdentityMatchStatus,
    LikelyGitHubLogin,
    LikelyMember,
    LikelyRole,
)
from products.signals.backend.github_identity.oauth_sync import (
    find_live_oauth_identities_for_logins,
    load_live_oauth_identities,
    org_github_integrations,
    revoke_approved_role_memberships,
)
from products.signals.backend.models import GitHubMemberMapping

DEFAULT_PROPOSED_MIN_CONFIDENCE = 0.80
_GITHUB_LOGIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$")


class GitHubMemberMappingNotFoundError(LookupError):
    pass


class InvalidGitHubMemberMappingError(ValueError):
    pass


class VerifiedGitHubMemberMappingError(ValueError):
    pass


def normalize_github_login(raw: str) -> str:
    cleaned = raw.strip().lstrip("@").strip().lower()
    if not cleaned or not _GITHUB_LOGIN_RE.match(cleaned):
        raise InvalidGitHubMemberMappingError("Enter a valid GitHub username, such as `octocat` or `@octocat`.")
    return cleaned


def resolve_organization_id(*, organization_id: UUID | str | None = None, team_id: int | None = None) -> UUID | None:
    if (organization_id is None) == (team_id is None):
        raise ValueError("Provide exactly one of organization_id or team_id.")
    if organization_id is not None:
        return UUID(str(organization_id))
    return Team.objects.filter(id=team_id).values_list("organization_id", flat=True).first()


def _parse_team_query(raw: str, default_organization: str | None) -> tuple[str | None, str] | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    without_at = cleaned[1:].strip() if cleaned.startswith("@") else cleaned
    if not without_at or "@" in without_at:
        return None
    if "/" in without_at:
        parts = without_at.split("/")
        if len(parts) != 2:
            return None
        org = parts[0].strip().lower()
        slug = parts[1].strip().lower()
        if not org or not slug:
            return None
        return org, slug
    slug = without_at.strip().lower()
    if not slug:
        return None
    org_opt: str | None = (
        default_organization.strip().lower() if default_organization and default_organization.strip() else None
    )
    return org_opt, slug


def _to_likely_role(ref: ExternalRoleReference) -> LikelyRole:
    status = IdentityMatchStatus.PROPOSED if ref.sync_mode == RoleSyncMode.PROPOSED else IdentityMatchStatus.CONFIRMED
    return LikelyRole(
        id=ref.role_id,
        name=ref.role_name,
        provider_organization_id=ref.provider_organization_id,
        provider_role_id=ref.provider_role_id,
        provider_role_slug=ref.provider_role_slug,
        sync_mode=ref.sync_mode,
        status=status,
        match_reason=ref.match_reason,
    )


def likely_roles(
    team_names: Sequence[str],
    *,
    organization_id: UUID | str | None = None,
    team_id: int | None = None,
    provider: str = "github",
    provider_organization_id: str | None = None,
    include_proposed: bool = True,
) -> dict[str, LikelyRole]:
    """Resolve external team handles or slugs to mapped PostHog roles from indexed Postgres rows."""
    org_id = resolve_organization_id(organization_id=organization_id, team_id=team_id)
    if org_id is None or not team_names:
        return {}

    references = [
        ref
        for ref in list_external_role_references(organization_id=org_id, provider=provider)
        if ref.orphaned_at is None and (include_proposed or ref.sync_mode != RoleSyncMode.PROPOSED)
    ]
    if not references:
        return {}

    by_org_and_token: dict[tuple[str, str], ExternalRoleReference] = {}
    by_token: dict[str, list[ExternalRoleReference]] = {}
    for ref in sorted(references, key=lambda ref: (ref.sync_mode == RoleSyncMode.PROPOSED, ref.id)):
        provider_org = ref.provider_organization_id.strip().lower()
        tokens = [
            token
            for token in (
                (ref.provider_role_slug or "").strip().lower(),
                ref.provider_role_id.strip().lower(),
            )
            if token
        ]
        for token in dict.fromkeys(tokens):
            by_org_and_token.setdefault((provider_org, token), ref)
            by_token.setdefault(token, []).append(ref)

    resolved: dict[str, LikelyRole] = {}
    for raw_name in dict.fromkeys(team_names):
        parsed = _parse_team_query(raw_name, provider_organization_id)
        if parsed is None:
            continue
        wanted_org, wanted_slug = parsed
        matched: ExternalRoleReference | None = None
        if wanted_org is not None:
            matched = by_org_and_token.get((wanted_org, wanted_slug))
        else:
            candidates = by_token.get(wanted_slug, [])
            if len({candidate.role_id for candidate in candidates}) == 1:
                matched = candidates[0]
        if matched is not None:
            resolved[raw_name] = _to_likely_role(matched)
    return resolved


def likely_role(
    team_name: str,
    *,
    organization_id: UUID | str | None = None,
    team_id: int | None = None,
    provider: str = "github",
    provider_organization_id: str | None = None,
    include_proposed: bool = True,
) -> LikelyRole | None:
    if not team_name or not team_name.strip():
        return None
    return likely_roles(
        [team_name],
        organization_id=organization_id,
        team_id=team_id,
        provider=provider,
        provider_organization_id=provider_organization_id,
        include_proposed=include_proposed,
    ).get(team_name)


def _to_likely_member(row: GitHubMemberMapping) -> LikelyMember | None:
    membership = row.organization_member
    if membership is None:
        return None
    user = membership.user
    return LikelyMember(
        organization_member_id=membership.id,
        user_id=user.id,
        user_uuid=user.uuid,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        github_login=row.github_login.lower(),
        status=IdentityMatchStatus(row.status),
        confidence=row.confidence,
        reason=row.reason,
    )


def _live_oauth_members_for_logins(org_id: UUID, logins_lower: frozenset[str]) -> dict[str, LikelyMember]:
    resolved: dict[str, LikelyMember] = {}
    for login_lc, identity in find_live_oauth_identities_for_logins(org_id, logins_lower).items():
        user = identity.membership.user
        resolved[login_lc] = LikelyMember(
            organization_member_id=identity.membership.id,
            user_id=user.id,
            user_uuid=user.uuid,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            github_login=login_lc,
            status=IdentityMatchStatus.VERIFIED,
            confidence=1.0,
            reason="Linked via GitHub OAuth.",
        )
    return resolved


def _reviewed_mapping_candidates(
    org_id: UUID,
    include_proposed: bool,
    min_confidence: float,
) -> QuerySet[GitHubMemberMapping]:
    eligible = Q(status=GitHubMemberMapping.Status.CONFIRMED)
    if include_proposed:
        eligible |= Q(status=GitHubMemberMapping.Status.PROPOSED, confidence__gte=min_confidence)
    return GitHubMemberMapping.objects.filter(
        eligible,
        organization_id=org_id,
        organization_member__organization_id=org_id,
        organization_member__user__is_active=True,
    ).select_related("organization_member__user")


def likely_members(
    github_logins: Iterable[str],
    *,
    organization_id: UUID | str | None = None,
    team_id: int | None = None,
    include_proposed: bool = False,
    min_confidence: float = DEFAULT_PROPOSED_MIN_CONFIDENCE,
) -> dict[str, LikelyMember]:
    """Resolve lowercased GitHub logins to PostHog organization members."""
    org_id = resolve_organization_id(organization_id=organization_id, team_id=team_id)
    logins_lower = frozenset(
        cleaned for raw in github_logins if raw and (cleaned := str(raw).strip().lstrip("@").strip().lower())
    )
    if org_id is None or not logins_lower:
        return {}

    resolved = _live_oauth_members_for_logins(org_id, logins_lower)
    rows = (
        _reviewed_mapping_candidates(org_id, include_proposed, min_confidence)
        .annotate(login=Lower("github_login"))
        .filter(login__in=logins_lower.difference(resolved))
    )
    for row in rows:
        member = _to_likely_member(row)
        if member is not None:
            resolved[member.github_login] = member
    return resolved


def likely_member(
    github_login: str,
    *,
    organization_id: UUID | str | None = None,
    team_id: int | None = None,
    include_proposed: bool = False,
    min_confidence: float = DEFAULT_PROPOSED_MIN_CONFIDENCE,
) -> LikelyMember | None:
    cleaned = github_login.strip().lstrip("@").strip().lower() if github_login else ""
    if not cleaned:
        return None
    return likely_members(
        [cleaned],
        organization_id=organization_id,
        team_id=team_id,
        include_proposed=include_proposed,
        min_confidence=min_confidence,
    ).get(cleaned)


def likely_github_logins(
    user_ids: Collection[int],
    *,
    organization_id: UUID | str | None = None,
    team_id: int | None = None,
    include_proposed: bool = False,
    min_confidence: float = DEFAULT_PROPOSED_MIN_CONFIDENCE,
) -> dict[int, LikelyGitHubLogin]:
    """Resolve PostHog user IDs in an organization to their mapped GitHub logins."""
    org_id = resolve_organization_id(organization_id=organization_id, team_id=team_id)
    wanted_ids = set(user_ids)
    if org_id is None or not wanted_ids:
        return {}

    identities = load_live_oauth_identities(org_id, user_ids=wanted_ids)
    candidates = [identity.github_login for identity in identities]
    missing = wanted_ids.difference(identity.membership.user_id for identity in identities)
    candidates.extend(
        _reviewed_mapping_candidates(org_id, include_proposed, min_confidence)
        .filter(organization_member__user_id__in=missing)
        .order_by("status", "-confidence", "id")
        .values_list("github_login", flat=True)
    )
    members = likely_members(
        candidates, organization_id=org_id, include_proposed=include_proposed, min_confidence=min_confidence
    )
    resolved: dict[int, LikelyGitHubLogin] = {}
    for login in candidates:
        member = members.get(login.lower())
        if member is None or member.user_id not in wanted_ids or member.user_id in resolved:
            continue
        resolved[member.user_id] = LikelyGitHubLogin(
            user_id=member.user_id,
            user_uuid=member.user_uuid,
            organization_member_id=member.organization_member_id,
            github_login=member.github_login,
            status=member.status,
            confidence=member.confidence,
            reason=member.reason,
        )
    return resolved


def likely_github_login(
    user_id: int,
    *,
    organization_id: UUID | str | None = None,
    team_id: int | None = None,
    include_proposed: bool = False,
    min_confidence: float = DEFAULT_PROPOSED_MIN_CONFIDENCE,
) -> LikelyGitHubLogin | None:
    return likely_github_logins(
        [user_id],
        organization_id=organization_id,
        team_id=team_id,
        include_proposed=include_proposed,
        min_confidence=min_confidence,
    ).get(user_id)


def to_member_mapping_record(row: GitHubMemberMapping) -> GitHubMemberMappingRecord:
    membership = row.organization_member
    user = membership.user if membership is not None else None
    return GitHubMemberMappingRecord(
        id=row.id,
        organization_member_id=membership.id if membership is not None else None,
        user_id=user.id if user is not None else None,
        user_uuid=user.uuid if user is not None else None,
        user_email=user.email if user is not None else None,
        user_first_name=user.first_name if user is not None else None,
        user_last_name=user.last_name if user is not None else None,
        github_login=row.github_login.lower(),
        github_user_id=row.github_user_id,
        status=GitHubMemberMappingStatus(row.status),
        role_sync_approved=row.github_user_id is not None
        and (
            row.status == GitHubMemberMapping.Status.VERIFIED
            or (row.status == GitHubMemberMapping.Status.CONFIRMED and row.role_sync_approved_by_id is not None)
        ),
        confidence=row.confidence,
        reason=row.reason,
        last_evaluated_at=row.last_evaluated_at,
        updated_at=row.updated_at,
    )


def list_github_member_mappings(
    *,
    organization_id: UUID | str,
    visible_membership_ids: set[str] | None,
    page: PageRequest,
    search: str = "",
) -> Page[GitHubMemberMappingRecord]:
    rows = GitHubMemberMapping.objects.filter(organization_id=organization_id).exclude(
        status=GitHubMemberMapping.Status.UNMATCHED
    )
    if visible_membership_ids is not None:
        rows = rows.filter(organization_member_id__in=visible_membership_ids)
    if term := search.strip():
        rows = rows.alias(
            member_name=Concat(
                "organization_member__user__first_name", Value(" "), "organization_member__user__last_name"
            )
        ).filter(
            Q(github_login__icontains=term.removeprefix("@") or term)
            | Q(organization_member__user__email__icontains=term)
            | Q(member_name__icontains=term)
        )
    priority = Case(
        When(status=GitHubMemberMapping.Status.VERIFIED, then=0),
        When(status=GitHubMemberMapping.Status.CONFIRMED, then=1),
        default=2,
    )
    ordered = rows.select_related("organization_member__user").order_by(priority, Lower("github_login"), "pk")
    return select_page(ordered, page).map(to_member_mapping_record)


def _resolve_role_sync_account_id(organization_id: UUID, login: str) -> int:
    installs = org_github_integrations(organization_id)
    if not installs:
        raise InvalidGitHubMemberMappingError(
            "Connect a GitHub organization before approving this mapping for role sync."
        )
    try:
        for record in installs.values():
            account_id = GitHubIntegration(
                record, source="signals_github_identity", priority=Priority.NORMAL
            ).get_user_id_by_login(login)
            if account_id is not None:
                return account_id
    except GitHubRateLimitError as exc:
        raise InvalidGitHubMemberMappingError("GitHub is rate limiting account lookups. Try again later.") from exc
    raise InvalidGitHubMemberMappingError(f"GitHub could not verify @{login}. Check the username and try again.")


def _require_current_role_sync_admin(row: GitHubMemberMapping, actor: User) -> None:
    if (
        not OrganizationMembership.objects.select_for_update(of=("self",))
        .filter(
            organization_id=row.organization_id,
            user=actor,
            user__is_active=True,
            level__gte=OrganizationMembership.Level.ADMIN,
        )
        .exists()
    ):
        raise PermissionDenied("Only organization admins or owners can manage role sync approval.")


def _approve_role_sync(
    row: GitHubMemberMapping, actor: User, account_id: int | None, *, member: OrganizationMembership | None = None
) -> None:
    if account_id is None or (
        row.role_sync_approved_by_id is not None and row.github_user_id is not None and row.github_user_id != account_id
    ):
        raise InvalidGitHubMemberMappingError(
            "The GitHub account for this mapping changed. Review it before approving role sync."
        )
    _require_current_role_sync_admin(row, actor)
    if member is not None and row.organization_member_id != member.id:
        revoke_approved_role_memberships(row)
        row.organization_member = member
    row.github_user_id = account_id
    row.role_sync_approved_by = actor


def upsert_manual_member_mapping(
    *,
    organization_id: UUID | str,
    github_login: str,
    organization_member_id: UUID | str,
    actor_user: User,
) -> GitHubMemberMappingRecord:
    """Assign or confirm a GitHub login to an organization member as an admin override."""
    org_id = UUID(str(organization_id))
    if not user_can_manage_organization_github_identity(organization_id=org_id, user=actor_user):
        raise PermissionDenied("Only organization admins can assign a GitHub username.")
    normalized_login = normalize_github_login(github_login)
    membership = (
        OrganizationMembership.objects.filter(organization_id=org_id, id=organization_member_id, user__is_active=True)
        .select_related("user")
        .first()
    )
    if membership is None:
        raise InvalidGitHubMemberMappingError("Select an active member of this organization.")

    verified = GitHubMemberMapping.objects.filter(
        organization_id=org_id, github_login__iexact=normalized_login, status=GitHubMemberMapping.Status.VERIFIED
    ).exists()
    account_id = None if verified else _resolve_role_sync_account_id(org_id, normalized_login)
    with transaction.atomic():
        row, _ = GitHubMemberMapping.objects.select_for_update().get_or_create(
            organization_id=org_id,
            github_login__iexact=normalized_login,
            defaults={"github_login": normalized_login},
        )
        if row.status == GitHubMemberMapping.Status.VERIFIED:
            if row.organization_member_id != membership.id:
                raise VerifiedGitHubMemberMappingError(
                    f"@{normalized_login} is verified via GitHub OAuth for another member and cannot be reassigned."
                )
            return to_member_mapping_record(row)

        _approve_role_sync(row, actor_user, account_id, member=membership)
        row.status = GitHubMemberMapping.Status.CONFIRMED
        row.confidence = 1.0
        row.reason = "Mapped manually in organization settings."
        row.rejected_organization_member_ids = [i for i in row.rejected_organization_member_ids if i != membership.id]
        row.last_evaluated_at = timezone.now()
        row.save()
    return to_member_mapping_record(row)


def _get_member_mapping(rows: QuerySet[GitHubMemberMapping], mapping_id: UUID | str) -> GitHubMemberMapping:
    try:
        return rows.get(pk=mapping_id)
    except GitHubMemberMapping.DoesNotExist as exc:
        raise GitHubMemberMappingNotFoundError(str(mapping_id)) from exc


def review_member_mapping(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    organization_member_id: UUID,
    actor_user: User,
    confirm: bool,
) -> GitHubMemberMappingRecord:
    org_id = UUID(str(organization_id))
    is_admin = user_can_manage_organization_github_identity(organization_id=org_id, user=actor_user)
    rows = GitHubMemberMapping.objects.filter(
        organization_id=org_id,
        organization_member_id=organization_member_id,
        organization_member__organization_id=org_id,
    )
    account_id = None
    if not is_admin:
        rows = rows.filter(organization_member__user_id=actor_user.id, role_sync_approved_by__isnull=True)
    elif confirm:
        candidate = _get_member_mapping(rows.only("github_login", "status", "updated_at"), mapping_id)
        if candidate.status != GitHubMemberMapping.Status.VERIFIED:
            account_id = _resolve_role_sync_account_id(org_id, candidate.github_login)
        rows = rows.filter(updated_at=candidate.updated_at)

    with transaction.atomic():
        row = _get_member_mapping(
            rows.select_for_update(of=("self",)).select_related("organization_member__user"), mapping_id
        )
        if row.status == GitHubMemberMapping.Status.VERIFIED:
            if confirm:
                return to_member_mapping_record(row)
            raise VerifiedGitHubMemberMappingError(
                "A GitHub OAuth mapping cannot be rejected without disconnecting GitHub on the user account."
            )

        if confirm:
            row.status = GitHubMemberMapping.Status.CONFIRMED
            row.confidence = 1.0
            if is_admin:
                _approve_role_sync(row, actor_user, account_id)
        else:
            if row.role_sync_approved_by_id is not None:
                _require_current_role_sync_admin(row, actor_user)
                revoke_approved_role_memberships(row)
            if organization_member_id not in row.rejected_organization_member_ids:
                row.rejected_organization_member_ids.append(organization_member_id)
            row.organization_member = None
            row.status = GitHubMemberMapping.Status.UNMATCHED
            row.confidence = 0.0
            row.reason = ""
            row.role_sync_approved_by = None
            row.github_user_id = None
        row.save()
    return to_member_mapping_record(row)


def user_can_manage_organization_github_identity(*, organization_id: UUID | str, user: User) -> bool:
    org_id = UUID(str(organization_id))
    return authorization.check(
        resource=Resource.organization(org_id),
        action=Action.EDIT,
        subject=Subject(user_id=user.id),
    )


def delete_member_mapping(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    actor_user: User,
) -> None:
    with transaction.atomic():
        row = _get_member_mapping(
            GitHubMemberMapping.objects.select_for_update().filter(organization_id=organization_id), mapping_id
        )
        if row.status == GitHubMemberMapping.Status.VERIFIED:
            raise VerifiedGitHubMemberMappingError(
                "A verified GitHub OAuth mapping cannot be deleted while the user's GitHub OAuth connection is active."
            )
        _require_current_role_sync_admin(row, actor_user)
        revoke_approved_role_memberships(row)
        row.delete()
