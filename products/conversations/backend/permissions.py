from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.views import APIView

from posthog.models.user import User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.consistency import fresh_authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action


class IsConversationsAdmin(BasePermission):
    message = "Only organization admins can manage conversation channels."

    def has_permission(self, request: Request, view: APIView) -> bool:
        user = request.user
        if not isinstance(user, User):
            return False

        # On project-nested viewsets (TeamAndOrgViewSetMixin) gate on the *routed* team's
        # organization so an org admin can't target another project by ID. Plain APIViews
        # have no routed team, so fall back to the user's current team.
        organization_id = None
        try:
            routed_team = getattr(view, "team", None)
        except Exception:
            routed_team = None
        if routed_team is not None:
            organization_id = routed_team.organization_id
        elif user.current_team is not None:
            organization_id = user.current_team.organization_id

        if organization_id is None:
            return False
        with fresh_authorization():
            return authorization.check(
                resource=Resource.organization(organization_id), action=Action.EDIT, subject=Subject(user_id=user.pk)
            )
