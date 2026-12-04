from posthog.models import Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType


def can_create_scout(user: User, canonical_team: Team) -> bool:
    """Whether ``user`` may create a scout on ``canonical_team``: editor access to skills, because the
    skill body is the prompt the scout agent runs. Access to the project itself is a separate check."""
    return authorization.check(
        resource=Resource(type=ResourceType.LLM_SKILL, project_id=canonical_team.id),
        action=Action.EDIT,
        subject=Subject(user_id=user.pk),
    )
