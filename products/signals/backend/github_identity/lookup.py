from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Sequence
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Subquery
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Lower
from django.utils import timezone

from social_django.models import UserSocialAuth

from posthog.dataclasses import frozen
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.models.user_integration import UserIntegration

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
from products.signals.backend.models import GitHubMemberMapping

DEFAULT_PROPOSED_MIN_CONFIDENCE = 0.80
_GITHUB_LOGIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$")
_OAUTH_IDENTITY_PAGE_SIZE = 500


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
        return organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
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


@frozen(order=True)
class _ReferenceRank:
    orphaned_penalty: int
    proposed_penalty: int
    id_text: str


def _reference_rank(ref: ExternalRoleReference) -> _ReferenceRank:
    return _ReferenceRank(
        orphaned_penalty=1 if ref.orphaned_at is not None else 0,
        proposed_penalty=1 if ref.sync_mode == RoleSyncMode.PROPOSED else 0,
        id_text=str(ref.id),
    )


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
        if include_proposed or ref.sync_mode != RoleSyncMode.PROPOSED
    ]
    if not references:
        return {}

    by_org_and_token: dict[tuple[str, str], ExternalRoleReference] = {}
    by_token: dict[str, list[ExternalRoleReference]] = {}
    for ref in sorted(references, key=_reference_rank):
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
            active_candidates = [candidate for candidate in candidates if candidate.orphaned_at is None]
            pool = active_candidates or candidates
            distinct_roles = {candidate.role_id for candidate in pool}
            if len(distinct_roles) == 1 and pool:
                matched = pool[0]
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


def _status_priority(status: str) -> int:
    if status == GitHubMemberMapping.Status.VERIFIED:
        return 0
    if status == GitHubMemberMapping.Status.CONFIRMED:
        return 1
    if status == GitHubMemberMapping.Status.PROPOSED:
        return 2
    return 3


def _to_likely_member(row: GitHubMemberMapping) -> LikelyMember | None:
    membership = row.organization_member
    if membership is None or not membership.user.is_active:
        return None
    if row.status not in {
        GitHubMemberMapping.Status.VERIFIED,
        GitHubMemberMapping.Status.CONFIRMED,
        GitHubMemberMapping.Status.PROPOSED,
    }:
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


def _iter_team_github_identity_rows(created_by_ids: Iterable[int]) -> list[object]:
    user_ids = tuple(created_by_ids)
    if not user_ids:
        return []
    rows: list[object] = []
    after_id: int | None = None
    while True:
        page = IntegrationManager.github.any.list_across_teams(
            CrossTeamFilter(
                created_by_ids=user_ids,
                has_config_key="connecting_user_github_login",
                limit=_OAUTH_IDENTITY_PAGE_SIZE,
                after_id=after_id,
            )
        )
        rows.extend(
            row
            for row in page
            if row.created_by_id is not None and row.config.get("connecting_user_github_login") is not None
        )
        if len(page) < _OAUTH_IDENTITY_PAGE_SIZE:
            break
        after_id = page[-1].id
    return rows


def _live_oauth_members_for_logins(org_id: UUID, logins_lower: frozenset[str]) -> dict[str, LikelyMember]:
    if not logins_lower:
        return {}
    member_sq = Subquery(OrganizationMembership.objects.filter(organization_id=org_id).values("user_id"))
    candidate_user_ids: set[int] = set()
    candidate_user_ids.update(
        UserSocialAuth.objects.filter(provider="github", user_id__in=member_sq)
        .annotate(_login_lc=Lower(KeyTextTransform("login", "extra_data")))
        .filter(_login_lc__in=sorted(logins_lower))
        .values_list("user_id", flat=True)
    )
    candidate_user_ids.update(
        UserIntegration.objects.filter(kind=UserIntegration.IntegrationKind.GITHUB, user_id__in=member_sq)
        .annotate(_login_lc=Lower(KeyTextTransform("login", KeyTransform("github_user", "config"))))
        .filter(_login_lc__in=sorted(logins_lower))
        .values_list("user_id", flat=True)
    )
    org_member_user_ids = list(
        OrganizationMembership.objects.filter(organization_id=org_id).values_list("user_id", flat=True)
    )
    for row in _iter_team_github_identity_rows(org_member_user_ids):
        login = getattr(row, "config", {}).get("connecting_user_github_login")
        created_by_id = getattr(row, "created_by_id", None)
        if isinstance(login, str) and created_by_id is not None and login.lower() in logins_lower:
            candidate_user_ids.add(created_by_id)

    if not candidate_user_ids:
        return {}

    memberships = list(
        OrganizationMembership.objects.filter(
            organization_id=org_id,
            user_id__in=candidate_user_ids,
            user__is_active=True,
        )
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
    team_rows_by_user: dict[int, list[object]] = {m.user_id: [] for m in memberships}
    for row in _iter_team_github_identity_rows(team_rows_by_user):
        created_by_id = getattr(row, "created_by_id", None)
        if created_by_id in team_rows_by_user:
            team_rows_by_user[created_by_id].append(row)

    resolved: dict[str, LikelyMember] = {}
    for membership in memberships:
        user = membership.user
        user._prefetched_github_integrations = team_rows_by_user[user.id]  # type: ignore[attr-defined]
        raw_login = user.get_github_login()
        if not raw_login:
            continue
        login_lc = raw_login.strip().lower()
        if login_lc in logins_lower and login_lc not in resolved:
            resolved[login_lc] = LikelyMember(
                organization_member_id=membership.id,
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

    allowed_statuses = [GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED]
    if include_proposed:
        allowed_statuses.append(GitHubMemberMapping.Status.PROPOSED)

    rows = list(
        GitHubMemberMapping.objects.annotate(_login_lc=Lower("github_login"))
        .filter(
            organization_id=org_id,
            _login_lc__in=sorted(logins_lower),
            organization_member__isnull=False,
            organization_member__user__is_active=True,
            status__in=allowed_statuses,
        )
        .select_related("organization_member__user")
    )

    resolved: dict[str, LikelyMember] = {}
    unmatched_logins = set(logins_lower)
    for row in sorted(rows, key=lambda r: (_status_priority(r.status), -r.confidence, str(r.id))):
        if row.status == GitHubMemberMapping.Status.PROPOSED and row.confidence < min_confidence:
            continue
        member = _to_likely_member(row)
        if member is not None and member.github_login not in resolved:
            resolved[member.github_login] = member
            unmatched_logins.discard(member.github_login)

    if unmatched_logins:
        resolved.update(_live_oauth_members_for_logins(org_id, frozenset(unmatched_logins)))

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


def _backfill_oauth_github_logins(org_id: UUID, missing_user_ids: set[int]) -> dict[int, LikelyGitHubLogin]:
    memberships = list(
        OrganizationMembership.objects.filter(
            organization_id=org_id,
            user_id__in=missing_user_ids,
            user__is_active=True,
        )
        .select_related("user")
        .prefetch_related(
            Prefetch(
                "user__integrations",
                UserIntegration.objects.filter(kind=UserIntegration.IntegrationKind.GITHUB),
                to_attr="_prefetched_github_user_integrations",
            ),
            Prefetch("user__social_auth", UserSocialAuth.objects.filter(provider="github")),
        )
    )
    team_rows_by_user: dict[int, list[object]] = {m.user_id: [] for m in memberships}
    for integration_row in _iter_team_github_identity_rows(team_rows_by_user):
        created_by_id = getattr(integration_row, "created_by_id", None)
        if created_by_id in team_rows_by_user:
            team_rows_by_user[created_by_id].append(integration_row)

    backfilled: dict[int, LikelyGitHubLogin] = {}
    for membership in memberships:
        user = membership.user
        user._prefetched_github_integrations = team_rows_by_user[user.id]  # type: ignore[attr-defined]
        raw_login = user.get_github_login()
        if raw_login:
            backfilled[user.id] = LikelyGitHubLogin(
                user_id=user.id,
                user_uuid=user.uuid,
                organization_member_id=membership.id,
                github_login=raw_login.strip().lower(),
                status=IdentityMatchStatus.VERIFIED,
                confidence=1.0,
                reason="Linked via GitHub OAuth.",
            )
    return backfilled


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

    allowed_statuses = [GitHubMemberMapping.Status.VERIFIED, GitHubMemberMapping.Status.CONFIRMED]
    if include_proposed:
        allowed_statuses.append(GitHubMemberMapping.Status.PROPOSED)

    rows = list(
        GitHubMemberMapping.objects.filter(
            organization_id=org_id,
            organization_member__user_id__in=wanted_ids,
            organization_member__user__is_active=True,
            status__in=allowed_statuses,
        ).select_related("organization_member__user")
    )

    resolved: dict[int, LikelyGitHubLogin] = {}
    for row in sorted(rows, key=lambda r: (_status_priority(r.status), -r.confidence, str(r.id))):
        if row.status == GitHubMemberMapping.Status.PROPOSED and row.confidence < min_confidence:
            continue
        membership = row.organization_member
        if membership is None or membership.user_id in resolved:
            continue
        resolved[membership.user_id] = LikelyGitHubLogin(
            user_id=membership.user_id,
            user_uuid=membership.user.uuid,
            organization_member_id=membership.id,
            github_login=row.github_login.lower(),
            status=IdentityMatchStatus(row.status),
            confidence=row.confidence,
            reason=row.reason,
        )

    missing_user_ids = wanted_ids - set(resolved)
    if missing_user_ids:
        resolved.update(_backfill_oauth_github_logins(org_id, missing_user_ids))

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
        confidence=row.confidence,
        reason=row.reason,
        last_evaluated_at=row.last_evaluated_at,
        updated_at=row.updated_at,
    )


def list_github_member_mappings(
    *,
    organization_id: UUID | str,
    include_unmatched: bool = True,
) -> list[GitHubMemberMappingRecord]:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    qs = GitHubMemberMapping.objects.filter(organization_id=org_id).select_related("organization_member__user")
    if not include_unmatched:
        qs = qs.exclude(status=GitHubMemberMapping.Status.UNMATCHED)
    rows = list(qs)
    rows.sort(key=lambda r: (_status_priority(r.status), r.github_login.lower(), str(r.id)))
    return [to_member_mapping_record(row) for row in rows]


def get_pending_member_mapping_for_user(
    *,
    organization_id: UUID | str,
    user: User,
) -> GitHubMemberMappingRecord | None:
    """Return the highest-confidence proposed GitHub mapping awaiting confirmation by ``user``."""
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    row = (
        GitHubMemberMapping.objects.filter(
            organization_id=org_id,
            organization_member__user_id=user.id,
            status=GitHubMemberMapping.Status.PROPOSED,
        )
        .select_related("organization_member__user")
        .order_by("-confidence", "-updated_at", "id")
        .first()
    )
    return to_member_mapping_record(row) if row is not None else None


def upsert_manual_member_mapping(
    *,
    organization_id: UUID | str,
    github_login: str,
    organization_member_id: UUID | str,
    actor_user: User,
) -> GitHubMemberMappingRecord:
    """Assign or confirm a GitHub login to an organization member as an admin override."""
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    normalized_login = normalize_github_login(github_login)
    member_id = (
        organization_member_id if isinstance(organization_member_id, UUID) else UUID(str(organization_member_id))
    )

    membership = (
        OrganizationMembership.objects.filter(organization_id=org_id, id=member_id, user__is_active=True)
        .select_related("user")
        .first()
    )
    if membership is None:
        raise InvalidGitHubMemberMappingError("Select an active member of this organization.")

    with transaction.atomic():
        existing = (
            GitHubMemberMapping.objects.select_for_update(of=("self",))
            .annotate(_login_lc=Lower("github_login"))
            .filter(organization_id=org_id, _login_lc=normalized_login)
            .select_related("organization_member__user")
            .first()
        )
        if existing is not None and existing.status == GitHubMemberMapping.Status.VERIFIED:
            if existing.organization_member_id != membership.id:
                raise VerifiedGitHubMemberMappingError(
                    f"@{normalized_login} is verified via GitHub OAuth for another member and cannot be reassigned."
                )
            return to_member_mapping_record(existing)

        rejected = [
            rejected_id
            for rejected_id in (existing.rejected_organization_member_ids if existing else [])
            if rejected_id != membership.id
        ]
        now = timezone.now()
        if existing is None:
            try:
                row = GitHubMemberMapping.objects.create(
                    organization_id=org_id,
                    organization_member=membership,
                    github_login=normalized_login,
                    status=GitHubMemberMapping.Status.CONFIRMED,
                    confidence=1.0,
                    reason="Mapped manually in organization settings.",
                    rejected_organization_member_ids=rejected,
                    last_evaluated_at=now,
                    confirmed_by=actor_user,
                )
            except IntegrityError as exc:
                raise InvalidGitHubMemberMappingError(
                    f"@{normalized_login} already has a mapping in this organization."
                ) from exc
        else:
            existing.organization_member = membership
            existing.github_login = normalized_login
            existing.status = GitHubMemberMapping.Status.CONFIRMED
            existing.confidence = 1.0
            existing.reason = existing.reason or "Confirmed in organization settings."
            existing.rejected_organization_member_ids = rejected
            existing.last_evaluated_at = now
            existing.confirmed_by = actor_user
            existing.save(
                update_fields=[
                    "organization_member",
                    "github_login",
                    "status",
                    "confidence",
                    "reason",
                    "rejected_organization_member_ids",
                    "last_evaluated_at",
                    "confirmed_by",
                    "updated_at",
                ]
            )
            row = existing
            row.organization_member = membership
    return to_member_mapping_record(row)


def _lock_member_mapping_for_review(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    actor_user: User,
    require_self: bool,
    require_linked_member: bool,
) -> GitHubMemberMapping:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    target_id = mapping_id if isinstance(mapping_id, UUID) else UUID(str(mapping_id))
    row = (
        GitHubMemberMapping.objects.select_for_update(of=("self",))
        .filter(organization_id=org_id, id=target_id)
        .select_related("organization_member__user")
        .first()
    )
    if row is None or (require_linked_member and row.organization_member is None):
        raise GitHubMemberMappingNotFoundError(str(target_id))
    if require_self and (row.organization_member is None or row.organization_member.user_id != actor_user.id):
        raise GitHubMemberMappingNotFoundError(str(target_id))
    return row


def confirm_member_mapping(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    actor_user: User,
    require_self: bool = False,
) -> GitHubMemberMappingRecord:
    with transaction.atomic():
        row = _lock_member_mapping_for_review(
            organization_id=organization_id,
            mapping_id=mapping_id,
            actor_user=actor_user,
            require_self=require_self,
            require_linked_member=True,
        )
        if row.status == GitHubMemberMapping.Status.VERIFIED:
            return to_member_mapping_record(row)

        row.status = GitHubMemberMapping.Status.CONFIRMED
        row.confidence = 1.0
        row.confirmed_by = actor_user
        row.save(update_fields=["status", "confidence", "confirmed_by", "updated_at"])
    return to_member_mapping_record(row)


def reject_member_mapping(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
    actor_user: User,
    require_self: bool = False,
) -> GitHubMemberMappingRecord:
    with transaction.atomic():
        row = _lock_member_mapping_for_review(
            organization_id=organization_id,
            mapping_id=mapping_id,
            actor_user=actor_user,
            require_self=require_self,
            require_linked_member=False,
        )
        if row.status == GitHubMemberMapping.Status.VERIFIED:
            raise VerifiedGitHubMemberMappingError(
                "A GitHub OAuth mapping cannot be rejected without disconnecting GitHub on the user account."
            )

        rejected = list(row.rejected_organization_member_ids or [])
        if row.organization_member_id is not None and row.organization_member_id not in rejected:
            rejected.append(row.organization_member_id)

        row.organization_member = None
        row.status = GitHubMemberMapping.Status.UNMATCHED
        row.confidence = 0.0
        row.reason = ""
        row.rejected_organization_member_ids = rejected
        row.confirmed_by = None
        row.save(
            update_fields=[
                "organization_member",
                "status",
                "confidence",
                "reason",
                "rejected_organization_member_ids",
                "confirmed_by",
                "updated_at",
            ]
        )
    return to_member_mapping_record(row)


def user_can_manage_organization_github_identity(*, organization_id: UUID | str, user: User) -> bool:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    return authorization.check(
        resource=Resource.organization(org_id),
        action=Action.EDIT,
        subject=Subject(user_id=user.id),
    )


def delete_member_mapping(
    *,
    organization_id: UUID | str,
    mapping_id: UUID | str,
) -> None:
    org_id = organization_id if isinstance(organization_id, UUID) else UUID(str(organization_id))
    target_id = mapping_id if isinstance(mapping_id, UUID) else UUID(str(mapping_id))
    row = GitHubMemberMapping.objects.filter(organization_id=org_id, id=target_id).first()
    if row is None:
        raise GitHubMemberMappingNotFoundError(str(target_id))
    if row.status == GitHubMemberMapping.Status.VERIFIED:
        raise VerifiedGitHubMemberMappingError(
            "A verified GitHub OAuth mapping cannot be deleted while the user's GitHub OAuth connection is active."
        )
    row.delete()
