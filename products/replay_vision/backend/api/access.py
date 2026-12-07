"""Request-level access checks shared by the Replay Vision viewsets."""

from typing import Any

from rest_framework.exceptions import PermissionDenied

from posthog.permissions import request_subject

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType


def can_access_resource(view: Any, resource_type: ResourceType, action: Action) -> bool:
    """Whether the request's user may take `action` on every `resource_type` resource of the view's team."""
    return authorization.check(
        resource=Resource(type=resource_type, project_id=view.team.pk),
        action=action,
        subject=request_subject(view.request),
    )


def require_recording_access(view: Any, activity: str) -> None:
    """Refuse a request whose user cannot view the project's recordings, since scanner output is derived from them."""
    if not can_access_resource(view, ResourceType.SESSION_RECORDING, Action.VIEW):
        raise PermissionDenied(f"{activity} requires session_recording read access.")
