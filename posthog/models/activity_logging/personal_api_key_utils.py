import uuid
import dataclasses
from collections import namedtuple
from collections.abc import Callable, Collection
from contextvars import ContextVar, Token
from types import TracebackType
from typing import Optional

from django.db.models import Count

from posthog.models import PersonalAPIKey
from posthog.models.activity_logging.activity_log import (
    ActivityContextBase,
    Detail,
    LogActivityEntry,
    bulk_log_activity,
)
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import get_organization_ids_in_key_scope
from posthog.models.team.team import Team
from posthog.user_permissions import UserPermissions

LogScope = namedtuple("LogScope", ["org_id", "team_id"])

_acting_organization_id: ContextVar[str | None] = ContextVar("personal_api_key_acting_organization_id", default=None)


def _canonical_organization_id(organization_id: str) -> str:
    return str(uuid.UUID(organization_id))


class OrganizationAdminKeyActionContext:
    """Marks key changes an admin of `organization_id` makes to a member's key.

    While it is active, rows in the other organizations the key reaches name no actor, and the
    other organizations that the key owner left get no row. The acting organization always keeps
    its row, with the admin as the actor.
    """

    def __init__(self, organization_id: str) -> None:
        self.organization_id = _canonical_organization_id(organization_id)
        self._token: Token[str | None] | None = None

    def __enter__(self) -> "OrganizationAdminKeyActionContext":
        self._token = _acting_organization_id.set(self.organization_id)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._token is not None:
            _acting_organization_id.reset(self._token)
            self._token = None


def get_acting_organization_id() -> str | None:
    return _acting_organization_id.get()


def _skip_organizations_owner_left[T](
    api_key: PersonalAPIKey,
    items: Collection[T],
    organization_id_of: Callable[[T], str],
    acting_organization_id: str | None,
) -> list[T]:
    """Drop the items in organizations that the key owner is not a member of, during an admin action.

    The acting organization keeps its items, so that its audit row with the admin as the actor
    survives when the owner's membership there ends during the action.
    """
    if acting_organization_id is None:
        return list(items)
    other_organization_ids = {_canonical_organization_id(organization_id_of(item)) for item in items} - {
        acting_organization_id
    }
    member_organization_ids: set[str] = set()
    if other_organization_ids:
        member_organization_ids = {
            str(organization_id)
            for organization_id in OrganizationMembership.objects.filter(
                user_id=api_key.user_id, organization_id__in=other_organization_ids
            ).values_list("organization_id", flat=True)
        }
    kept_organization_ids = member_organization_ids | {acting_organization_id}
    return [item for item in items if _canonical_organization_id(organization_id_of(item)) in kept_organization_ids]


def _acted_from_outside(organization_id: str, acting_organization_id: str | None) -> bool:
    return acting_organization_id is not None and _canonical_organization_id(organization_id) != acting_organization_id


@dataclasses.dataclass(frozen=True)
class PersonalAPIKeyContext(ActivityContextBase):
    user_id: Optional[int] = None
    user_email: Optional[str] = None
    user_name: Optional[str] = None
    user_type: Optional[str] = None
    organization_name: Optional[str] = None
    team_name: Optional[str] = None
    scopes: list[str] = dataclasses.field(default_factory=list)
    acted_by_user_outside_organization: bool = False


def get_personal_api_key_access_locations(api_key: PersonalAPIKey) -> set[LogScope]:
    """Calculate where activity logs should be created for a PersonalAPIKey based on its scope."""
    if api_key.scoped_teams:
        # `organization_id` is a column on the team row, so no organization join is needed.
        team_organization_ids = {
            team_id: str(organization_id)
            for organization_id, team_id in Team.objects.filter(pk__in=api_key.scoped_teams).values_list(
                "organization_id", "id"
            )
        }
        organization_ids = get_organization_ids_in_key_scope(api_key, team_organization_ids) or frozenset()
        return {
            LogScope(organization_id, team_id)
            for team_id, organization_id in team_organization_ids.items()
            if organization_id in organization_ids
        }
    elif api_key.scoped_organizations:
        return {LogScope(str(org_id), None) for org_id in api_key.scoped_organizations}
    else:
        user_permissions = UserPermissions(api_key.user)
        return {LogScope(str(org_id), None) for org_id in user_permissions.organization_memberships.keys()}


def calculate_access_set(api_key: PersonalAPIKey) -> set[LogScope]:
    """Legacy wrapper for get_personal_api_key_access_locations."""
    return get_personal_api_key_access_locations(api_key)


def expand_org_access_to_teams(api_key: PersonalAPIKey, org_ids: list[str]) -> set[LogScope]:
    """Expand organization-level access to all teams within those orgs."""
    if not org_ids:
        return set()

    teams = Team.objects.filter(organization_id__in=org_ids).values("id", "organization_id")
    return {LogScope(str(team["organization_id"]), team["id"]) for team in teams}


def get_org_team_counts(org_ids: list[str]) -> dict[str, int]:
    """Get the number of teams in each organization."""
    org_counts = (
        Team.objects.filter(organization_id__in=org_ids).values("organization_id").annotate(team_count=Count("id"))
    )
    return {str(item["organization_id"]): item["team_count"] for item in org_counts}


def team_represents_entire_org(team_locations: set[LogScope]) -> dict[str, bool]:
    """Check if each team represents the entire organization (is the only team in that org)."""
    if not team_locations:
        return {}

    org_ids = list({loc.org_id for loc in team_locations})
    org_team_counts = get_org_team_counts(org_ids)

    result = {}
    for location in team_locations:
        total_teams_in_org = org_team_counts.get(location.org_id, 0)
        result[f"{location.org_id}:{location.team_id}"] = total_teams_in_org == 1

    return result


def get_teams_representing_full_orgs(lost_access: set[LogScope]) -> set[str]:
    """Get organization IDs where all teams are being revoked (should be org-level revocation)."""
    if not lost_access:
        return set()

    org_lost_teams: dict[str, set[int]] = {}
    for location in lost_access:
        if location.team_id is not None:
            if location.org_id not in org_lost_teams:
                org_lost_teams[location.org_id] = set()
            org_lost_teams[location.org_id].add(location.team_id)

    if not org_lost_teams:
        return set()

    org_ids = list(org_lost_teams.keys())
    org_team_counts = get_org_team_counts(org_ids)

    full_org_revocations = set()
    for org_id, lost_team_ids in org_lost_teams.items():
        total_teams = org_team_counts.get(org_id, 0)
        if total_teams > 0 and len(lost_team_ids) == total_teams:
            full_org_revocations.add(org_id)

    return full_org_revocations


def calculate_scope_change_logs(before_api_key: PersonalAPIKey, after_api_key: PersonalAPIKey, changes) -> list[dict]:
    """Calculate all activity logs needed for a scope change.

    Returns only 'created' and 'revoked' activities:
    - 'created': New access gained to a location
    - 'revoked': Access lost from a location
    - NO 'updated' activities for scope changes
    - Handles edge cases for single-team organizations and full-org revocations
    """
    before_access = calculate_access_set(before_api_key)
    after_access = calculate_access_set(after_api_key)

    if not before_api_key.scoped_teams and before_api_key.scoped_organizations and after_api_key.scoped_teams:
        before_access = expand_org_access_to_teams(before_api_key, before_api_key.scoped_organizations)

    logs = []

    gained = after_access - before_access

    filtered_gained = set()
    for location in gained:
        if location.team_id is None:
            equivalent_team_access_before = any(
                before_loc.org_id == location.org_id and before_loc.team_id is not None for before_loc in before_access
            )
            if equivalent_team_access_before:
                before_teams_in_org = {
                    before_loc
                    for before_loc in before_access
                    if before_loc.org_id == location.org_id and before_loc.team_id is not None
                }
                team_equivalency = team_represents_entire_org(before_teams_in_org)
                if any(team_equivalency.values()):
                    continue

        filtered_gained.add(location)

    for location in filtered_gained:
        logs.append(
            {"organization_id": location.org_id, "team_id": location.team_id, "activity": "created", "type": None}
        )

    lost = before_access - after_access
    full_org_revocations = get_teams_representing_full_orgs(lost)

    filtered_lost = set()
    for location in lost:
        if location.team_id is not None and location.org_id in full_org_revocations:
            continue
        filtered_lost.add(location)

    for org_id in full_org_revocations:
        # Don't add org-level revocation if we're also gaining org-level access
        org_scope = LogScope(org_id, None)
        if org_scope not in filtered_gained and org_scope not in after_access:
            filtered_lost.add(org_scope)

    for location in filtered_lost:
        logs.append(
            {"organization_id": location.org_id, "team_id": location.team_id, "activity": "revoked", "type": None}
        )

    return logs


def log_personal_api_key_scope_change(
    before_api_key: PersonalAPIKey, after_api_key: PersonalAPIKey, user, was_impersonated: bool, changes
):
    """Log activity for PersonalAPIKey scope changes with proper created/revoked logic."""
    acting_organization_id = get_acting_organization_id()
    log_entries = _skip_organizations_owner_left(
        after_api_key,
        calculate_scope_change_logs(before_api_key, after_api_key, changes),
        lambda log_entry: log_entry["organization_id"],
        acting_organization_id,
    )

    bulk_entries: list[LogActivityEntry] = []
    for log_entry in log_entries:
        team_id = log_entry["team_id"]
        org_id = log_entry["organization_id"]
        external_actor = _acted_from_outside(org_id, acting_organization_id)

        detail_data = Detail(
            changes=changes,
            name=after_api_key.mask_value,
            context=PersonalAPIKeyContext(
                user_id=after_api_key.user_id,
                user_email=after_api_key.user.email,
                user_name=after_api_key.user.get_full_name(),
                user_type=after_api_key.user.type,
                organization_name=get_organization_name(log_entry["organization_id"])
                if log_entry["organization_id"]
                else None,
                team_name=get_team_name(team_id) if team_id else None,
                scopes=after_api_key.scopes,
                acted_by_user_outside_organization=external_actor,
            ),
        )

        bulk_entries.append(
            {
                "organization_id": uuid.UUID(org_id),
                "team_id": team_id,
                "user": user,
                "was_impersonated": was_impersonated,
                "item_id": after_api_key.id,
                "scope": "PersonalAPIKey",
                "activity": log_entry["activity"],
                "detail": detail_data,
                "external_actor": external_actor,
            }
        )

    bulk_log_activity(bulk_entries)


def get_organization_name(org_id: str) -> str:
    """Get organization name from ID, with fallback."""
    try:
        from posthog.models.organization import Organization

        organization = Organization.objects.filter(id=org_id).first()
        if organization:
            return organization.name
    except Exception:
        pass
    return "Unknown Organization"


def get_team_name(team_id: Optional[int]) -> str:
    """Get team name from ID, with fallback."""
    try:
        team = Team.objects.filter(id=team_id).first()
        if team:
            return team.name
    except Exception:
        pass
    return "Unknown Project"


def log_personal_api_key_activity(api_key: PersonalAPIKey, activity: str, user, was_impersonated: bool, changes=None):
    """Create activity logs for PersonalAPIKey operations at appropriate organization/team levels."""
    acting_organization_id = get_acting_organization_id()
    access_locations = _skip_organizations_owner_left(
        api_key,
        get_personal_api_key_access_locations(api_key),
        lambda location: location.org_id,
        acting_organization_id,
    )

    if acting_organization_id is not None and not any(
        _canonical_organization_id(location.org_id) == acting_organization_id for location in access_locations
    ):
        access_locations.append(LogScope(acting_organization_id, None))

    log_entries: list[LogActivityEntry] = []
    for location in access_locations:
        external_actor = _acted_from_outside(location.org_id, acting_organization_id)
        log_entries.append(
            {
                "organization_id": uuid.UUID(location.org_id),
                "team_id": location.team_id,
                "user": user,
                "was_impersonated": was_impersonated,
                "item_id": api_key.id,
                "scope": "PersonalAPIKey",
                "activity": activity,
                "detail": Detail(
                    changes=changes,
                    name=api_key.mask_value,
                    context=PersonalAPIKeyContext(
                        user_id=api_key.user_id,
                        user_email=api_key.user.email,
                        user_name=api_key.user.get_full_name(),
                        user_type=api_key.user.type,
                        organization_name=get_organization_name(location.org_id),
                        team_name=get_team_name(location.team_id),
                        scopes=api_key.scopes,
                        acted_by_user_outside_organization=external_actor,
                    ),
                ),
                "external_actor": external_actor,
            }
        )

    bulk_log_activity(log_entries)
