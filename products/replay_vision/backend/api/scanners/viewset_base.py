"""The base the scanner viewset's action mixins type-check against."""

from typing import TYPE_CHECKING

from posthog.permissions import request_subject

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType

if TYPE_CHECKING:
    from rest_framework import viewsets

    from posthog.api.routing import TeamAndOrgViewSetMixin

    from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin

    class ScannerViewSetBase(TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.ModelViewSet):
        pass

else:
    # Plain object at runtime, so the mixins add only their own actions to the viewset's MRO.
    ScannerViewSetBase = object


def can_access_resource(view: "ScannerViewSetBase", resource_type: ResourceType, action: Action) -> bool:
    """Whether the request's user may take `action` on every `resource_type` resource of the view's team."""
    return authorization.check(
        resource=Resource(type=resource_type, project_id=view.team.pk),
        action=action,
        subject=request_subject(view.request),
    )
