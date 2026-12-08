from uuid import UUID

from posthog.models import Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.customer_analytics.backend.facade.api import ResourceForbiddenError, _get_external_account_by_external_id
from products.customer_analytics.backend.logic.account_access import can_create_account
from products.workflows.backend.facade.api import get_workflow_owner_id


def authorize_workflow_account_operation(*, team: Team, workflow_id: UUID, external_id: str, action: Action) -> None:
    owner_id = get_workflow_owner_id(team_id=team.id, workflow_id=workflow_id)
    owner = User.objects.filter(id=owner_id, is_active=True).first()
    if owner is None:
        raise ResourceForbiddenError
    subject = Subject(user_id=owner.pk)
    project_id = team.parent_team_id or team.id
    if any(
        not authorization.check(resource=Resource.project(team_id), action=Action.VIEW, subject=subject)
        for team_id in {team.id, project_id}
    ):
        raise ResourceForbiddenError
    account = _get_external_account_by_external_id(project_id, external_id)
    if action == Action.CREATE and account is None:
        if not can_create_account(team=team, user=owner):
            raise ResourceForbiddenError
        return
    if not authorization.check(
        resource=Resource(
            type=ResourceType.ACCOUNT,
            project_id=project_id,
            id=str(account.pk) if account else None,
            created_by_id=account.created_by_id if account else None,
        ),
        action=Action.VIEW if action == Action.CREATE else action,
        subject=subject,
    ):
        raise ResourceForbiddenError
