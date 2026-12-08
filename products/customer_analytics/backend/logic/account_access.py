from posthog.models import Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType


def can_create_account(*, team: Team, user: User) -> bool:
    project_id = team.parent_team_id or team.id
    subject = Subject(user_id=user.pk)
    return authorization.check(
        resource=Resource.project(project_id), action=Action.VIEW, subject=subject
    ) and authorization.check(
        resource=Resource(type=ResourceType.ACCOUNT, project_id=project_id), action=Action.CREATE, subject=subject
    )
