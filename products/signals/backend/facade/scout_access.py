"""Who may read and write scout data, for views in signals and in other products."""

from collections.abc import Sequence

from posthog.models import Team

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action

CANONICAL_TEAM_ACCESS_DENIED_MESSAGE = "You don't have access to the project that owns this data."


def has_canonical_team_access(team: Team, user_id: int | None, scoped_team_ids: Sequence[int] | None) -> bool:
    """Whether an authenticated caller may act on scout data for `team`.

    Scout rows canonicalize to the parent team on save. So for a child environment the caller needs
    membership of the parent team, and a credential scoped to some teams must include the parent.
    `scoped_team_ids` is None or empty when the credential has no team restriction.
    """
    if team.parent_team_id is None or team.parent_team_id == team.id or team.parent_team is None:
        return True
    if user_id is None or (scoped_team_ids and team.parent_team_id not in scoped_team_ids):
        return False
    return authorization.check(
        resource=Resource.project(team.parent_team_id),
        action=Action.VIEW,
        subject=Subject(user_id=user_id),
    )
