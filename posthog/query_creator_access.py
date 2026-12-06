from collections.abc import Callable, Iterable
from typing import Any, Optional

from django.db.models import Model

from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User
from posthog.ph_client import ph_scoped_capture

from products.access_control.backend.facade.contracts import ObjectAccessRef
from products.access_control.backend.facade.user_access_control import (
    UserAccessControl,
    UserAccessControlError,
    model_to_resource,
)
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType

# The API error codes for a write refused because the owner can no longer run the resource, one per cause.
# Shared by subscriptions and alerts; the frontend offers to take ownership when it sees either.
OWNER_LEFT_ORGANIZATION_CODE = "owner_left_organization"
OWNER_LOST_ACCESS_CODE = "owner_lost_access"


class CreatorLeftOrganizationError(Exception):
    """A background query refused to run because its owner is no longer in the organization."""

    def __init__(self) -> None:
        super().__init__("The owner is no longer in the organization.")


def creator_access_revoked(user: Optional[User], team: Team) -> bool:
    """True when `user` no longer has access to `team`: they were deleted (`user is None`),
    deactivated, or are no longer a member of the team's org.
    """
    if user is None:
        return True
    if not user.is_active:
        return True
    return not OrganizationMembership.objects.filter(organization_id=team.organization_id, user=user).exists()


def assert_creator_can_run(user: Optional[User], team: Team, *objects: Model | ObjectAccessRef | None) -> None:
    """Raise when `user` can no longer run a background query for `team` as its owner.

    `CreatorLeftOrganizationError` when they were deleted (`user is None`), deactivated, or left the
    team's org. `UserAccessControlError` when they are still in the org but cannot view the project
    or one of `objects`. Background jobs load their dashboard and insight directly, so nothing else
    checks object access for them. Organization admins pass, and a `None` object is skipped.

    An object that the caller holds only as a contract passes as its `ObjectAccessRef`. The ref is
    checked with the rules of the team that stores the object.
    """
    if user is None or creator_access_revoked(user, team):
        raise CreatorLeftOrganizationError()
    user_access_control = UserAccessControl(user=user, team=team)
    # Object rules do not consult the project, so a member shut out of a private project is checked first.
    if not user_access_control.has_project_access:
        raise UserAccessControlError("project", "viewer", str(team.pk))
    for obj in objects:
        if obj is None:
            continue
        if isinstance(obj, ObjectAccessRef):
            owner_access = user_access_control.for_team_ids([obj.team_id]).get(obj.team_id)
            if owner_access is None or not owner_access.check_access_level_for_ref(obj, "viewer"):
                raise UserAccessControlError(obj.resource, "viewer", obj.id)
            continue
        resource = model_to_resource(obj)
        # A model with no scope has no access rules, so there is nothing to deny.
        if resource is not None and not user_access_control.check_access_level_for_object(obj, "viewer"):
            raise UserAccessControlError(resource, "viewer", str(obj.pk))


def insight_ids_creator_cannot_view(user: Optional[User], team: Team, insights: Iterable[Model]) -> set[Any]:
    """The primary keys of `insights` that `user` cannot view. Empty for an ownerless job, which has no user to check.

    A background render loads a dashboard's tiles directly, so nothing else applies each tile's own access rules.
    """
    insights = list(insights)
    if user is None or not insights:
        return set()
    if not user.is_active:
        return {insight.pk for insight in insights}
    subject = Subject(user_id=user.pk)
    # A tile can come from another environment of the project, and object rules do not consult the project.
    team_ids = list({team.pk, *(insight_team_id for insight in insights if (insight_team_id := _team_id(insight)))})
    resources = [
        Resource(
            type=ResourceType.INSIGHT,
            id=str(insight.pk),
            project_id=_team_id(insight),
            created_by_id=getattr(insight, "created_by_id", None),
        )
        for insight in insights
    ]
    with authorization.authorization_session():
        results = authorization.check(
            [
                CheckRequest(resource=resource, action=Action.VIEW, subject=subject)
                for resource in (*(Resource.project(team_id) for team_id in team_ids), *resources)
            ]
        )
    in_project: dict[Optional[int], bool] = dict(zip(team_ids, results))
    viewable = results[len(team_ids) :]
    return {
        insight.pk
        for insight, can_view in zip(insights, viewable)
        if not (in_project[team.pk] and in_project.get(_team_id(insight), True) and can_view)
    }


def _team_id(insight: Model) -> Optional[int]:
    return getattr(insight, "team_id", None)


def insight_hidden_from_creator(user: Optional[User], team: Team, insights: Iterable[Model]) -> Callable[[Model], bool]:
    """A test for whether `user` cannot view an insight. `insights` are checked now, in one batch; any other on demand."""
    insights = list(insights)
    known = {insight.pk for insight in insights}
    hidden = insight_ids_creator_cannot_view(user, team, insights)

    def is_hidden(insight: Model) -> bool:
        if insight.pk in known:
            return insight.pk in hidden
        return bool(insight_ids_creator_cannot_view(user, team, [insight]))

    return is_hidden


def owner_unavailable_code(error: Exception) -> str:
    """The API error code for `error`, as raised by `assert_creator_can_run`. A deleted owner counts as one who left."""
    return OWNER_LEFT_ORGANIZATION_CODE if isinstance(error, CreatorLeftOrganizationError) else OWNER_LOST_ACCESS_CODE


def describe_owner_unavailable(user: Optional[User], error: Exception) -> str:
    """One sentence on why `user` can no longer run a resource, for the person trying to enable it.

    `error` is what `assert_creator_can_run` raised for them.
    """
    if user is None:
        return "It runs with the access of its creator, whose account was deleted."
    if isinstance(error, CreatorLeftOrganizationError):
        return f"It runs with the access of its creator, {user.email}, who is no longer in the organization."
    return f"It runs with the access of its creator, {user.email}, who no longer has access to the data it reads."


def report_creator_access_revoked(
    *,
    user: Optional[User],
    team: Team,
    source: str,
    error: BaseException,
    properties: Optional[dict[str, Any]] = None,
    reason: Optional[str] = None,
) -> None:
    """Record an analytics event for a background query that failed because its creator lost access
    (see `creator_access_revoked`). Attributed to the team — the creator may be gone or anonymous.
    `source` names the caller ("export", "alert", "cache_warming"). Pass `reason` when the creator is
    still a member but has no access to a resource the query needs.
    """
    if reason is None:
        reason = "deleted" if user is None else "deactivated" if not user.is_active else "left_org"
    # Attributed to the team — the creator may be deleted or anonymous.
    with ph_scoped_capture() as capture:
        capture(
            distinct_id=str(team.uuid),
            # Name of the PostHog analytics event we emit - not an error or log message.
            event="background query creator access revoked",
            properties={
                "source": source,
                "reason": reason,
                "team_id": team.id,
                "organization_id": str(team.organization_id),
                "creator_user_id": user.id if user else None,
                "error": str(error),
                **(properties or {}),
            },
        )
