from posthog.models import Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType


def may_read_reports(*, user: User, team: Team) -> bool:
    return authorization.check(
        resource=Resource(type=ResourceType.TASK, project_id=team.id),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    )


def may_write_reports(*, user: User, team: Team) -> bool:
    return authorization.check(
        resource=Resource(type=ResourceType.TASK, project_id=team.id),
        action=Action.EDIT,
        subject=Subject(user_id=user.pk),
    )
