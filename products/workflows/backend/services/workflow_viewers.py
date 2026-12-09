from collections.abc import Collection
from uuid import UUID

from posthog.models import OrganizationDomain, Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType


def users_who_can_view_workflow(
    team: Team, hog_flow_id: str, created_by_id: int | None, users: Collection[User]
) -> list[User]:
    """The `users` that the workflow detail route lets view this workflow, checked the way that route checks them."""
    workflows = Resource(type=ResourceType.HOG_FLOW, project_id=team.id)
    # Access rules store the canonical id, so another spelling would miss an object-level denial.
    workflow = Resource(
        type=ResourceType.HOG_FLOW, id=str(UUID(hog_flow_id)), project_id=team.id, created_by_id=created_by_id
    )
    with authorization.authorization_session():
        return [
            user
            for user in users
            if not OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(user, team.organization)
            and _can_view_workflow(Subject(user_id=user.pk), Resource.project(team.id), workflows, workflow)
        ]


def workflows_user_can_view(team: Team, user: User, workflows: Collection[tuple[str, int | None]]) -> set[str]:
    """The ids of `workflows`, given as (id, creator id), that `users_who_can_view_workflow` would let `user` view."""
    if not workflows or OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(user, team.organization):
        return set()
    subject = Subject(user_id=user.pk)
    project = Resource.project(team.id)
    all_workflows = Resource(type=ResourceType.HOG_FLOW, project_id=team.id)
    with authorization.authorization_session():
        return {
            workflow_id
            for workflow_id, created_by_id in workflows
            if _can_view_workflow(
                subject,
                project,
                all_workflows,
                Resource(
                    type=ResourceType.HOG_FLOW,
                    id=str(UUID(workflow_id)),
                    project_id=team.id,
                    created_by_id=created_by_id,
                ),
            )
        }


def _can_view_workflow(subject: Subject, project: Resource, workflows: Resource, workflow: Resource) -> bool:
    in_project, on_workflows, on_workflow = authorization.check(
        [
            CheckRequest(resource=resource, action=Action.VIEW, subject=subject)
            for resource in (project, workflows, workflow)
        ]
    )
    return in_project and on_workflow and (on_workflows or _granted_any(subject, workflows))


def _granted_any(subject: Subject, workflows: Resource) -> bool:
    allowed = authorization.list_objects(resource=workflows, action=Action.VIEW, subject=subject)
    return allowed.complete and not allowed.excluded and bool(allowed.ids)
