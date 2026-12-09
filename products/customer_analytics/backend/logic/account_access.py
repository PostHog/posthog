from posthog.models import Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.resources import resource_for_object
from products.customer_analytics.backend.models import Account


def can_access_account(account: Account, user: User | None, action: Action) -> bool:
    if user is None:
        return True
    # Concurrent creates can add object rules after project authorization has cached them.
    authorization.refresh_current_rules()
    subject = Subject(user_id=user.pk)
    return authorization.check(
        resource=Resource.project(account.team_id), action=Action.VIEW, subject=subject
    ) and authorization.check(resource=resource_for_object(account), action=action, subject=subject)


def can_create_account(*, team: Team, user: User) -> bool:
    project_id = team.parent_team_id or team.id
    subject = Subject(user_id=user.pk)
    return authorization.check(
        resource=Resource.project(project_id), action=Action.VIEW, subject=subject
    ) and authorization.check(
        resource=Resource(type=ResourceType.ACCOUNT, project_id=project_id), action=Action.CREATE, subject=subject
    )
