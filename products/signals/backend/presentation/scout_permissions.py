from typing import cast

from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.views import APIView

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.models import User
from posthog.permissions import REQUIRED_LEVEL_ACTIONS, AccessControlPermission, get_authenticator_user_credential

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.signals.backend.facade.scout_access import CANONICAL_TEAM_ACCESS_DENIED_MESSAGE, has_canonical_team_access


class ScoutCanonicalTeamAccessPermission(BasePermission):
    """Authorize requests against the project that owns the scout data."""

    message = CANONICAL_TEAM_ACCESS_DENIED_MESSAGE

    def has_permission(self, request: Request, view: APIView) -> bool:
        team_view = cast(TeamAndOrgViewSetMixin, view)
        if not request.user.is_authenticated:
            # Unreachable while `IsAuthenticated` runs ahead of this class, but deny rather than
            # allow, so this class can never be the reason an anonymous request gets through.
            return False
        credential = get_authenticator_user_credential(request.successful_authenticator)
        scoped_team_ids = credential.scoped_teams if credential is not None else None
        user_id = request.user.pk if isinstance(request.user, User) else None
        team = team_view.team
        if not has_canonical_team_access(team, user_id, scoped_team_ids):
            return False
        parent_id = team.parent_team_id
        if parent_id is None or parent_id == team.pk or getattr(view, "scope_object", None) != "signal_scout":
            return True
        level = AccessControlPermission().required_access_level(request, view)
        return (
            user_id is not None
            and level is not None
            and authorization.check(
                resource=Resource(type=ResourceType.SIGNAL_SCOUT, project_id=parent_id),
                action=REQUIRED_LEVEL_ACTIONS[level],
                subject=Subject(user_id=user_id),
            )
        )
