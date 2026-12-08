from uuid import UUID

from posthog.models import Team, User

from products.access_control.backend.facade.user_access_control import (
    UserAccessControl,
    access_level_satisfied_for_resource,
)
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.customer_analytics.backend.facade.api import ResourceForbiddenError
from products.workflows.backend.facade.api import get_workflow_owner_id


def require_workflow_account_permission(*, team: Team, user: User, action: Action, delegating: bool) -> None:
    project_id = team.parent_team_id or team.id
    subject = Subject(user_id=user.pk)
    if not all(
        authorization.check(resource=Resource.project(team_id), action=Action.VIEW, subject=subject)
        for team_id in {team.id, project_id}
    ) or not authorization.check(
        resource=Resource(type=ResourceType.ACCOUNT, project_id=project_id), action=action, subject=subject
    ):
        raise ResourceForbiddenError
    if delegating:
        access = UserAccessControl(user=user, team=Team.objects.get(pk=project_id))
        floor = access.stored_rule_floor(("project", "customer_analytics", "account"))
        # A saved step can resolve any account while running under the workflow owner's authority.
        if floor is not None and not access_level_satisfied_for_resource(
            "account", floor, "viewer" if action == Action.VIEW else "editor"
        ):
            raise ResourceForbiddenError


def get_workflow_account_actor(*, team: Team, workflow_id: UUID, caller_id: int | None = None) -> User:
    owner_id = get_workflow_owner_id(team_id=team.id, workflow_id=workflow_id)
    owner = User.objects.filter(id=caller_id if caller_id is not None else owner_id, is_active=True).first()
    if owner is None:
        raise ResourceForbiddenError
    subject = Subject(user_id=owner.pk)
    project_id = team.parent_team_id or team.id
    if any(
        not authorization.check(resource=Resource.project(team_id), action=Action.VIEW, subject=subject)
        for team_id in {team.id, project_id}
    ):
        raise ResourceForbiddenError
    return owner
