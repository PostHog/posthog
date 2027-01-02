"""Request-level access checks shared by the Replay Vision viewsets."""

import uuid
from typing import Any

from rest_framework.exceptions import NotFound, PermissionDenied

from posthog.permissions import request_subject

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.scanner_access import (
    can_read_targeted_experiment,
    scanners_for_reading_observations,
)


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


def scanner_for_recording_derived_read(
    viewset: Any,
    scanner_id_kwarg: str = "parent_lookup_scanner_id",
    *,
    configured_only: bool = False,
    activity: str = "Reading replay observations",
) -> ReplayScanner:
    """The scanner named in a nested route's URL, once the caller may read what it produced.

    Observations and the scout reports written from them are both recording-derived, so both inherit
    the scanner's own RBAC *and* require session_recording read. Shared so that bar has one
    definition: a viewset that gates on only half of it leaks recording content. `configured_only`
    refuses an inline scan's scanner, for routes that schedule or dispatch work on it.
    """
    try:
        scanner_id = uuid.UUID(viewset.kwargs[scanner_id_kwarg])
    except (KeyError, ValueError):
        raise NotFound()
    scanners = ReplayScanner.objects if configured_only else scanners_for_reading_observations(viewset.team_id)
    scanner = scanners.filter(team_id=viewset.team_id, id=scanner_id).first()
    if scanner is None:
        raise NotFound()
    viewset.check_object_permissions(viewset.request, scanner)
    require_recording_access(viewset, activity)
    # An experiment scanner's output is that experiment's exposed sessions, so reading it needs
    # experiment access too. Not-found, not 403: a denied experiment scanner reads as if it doesn't
    # exist, matching the serializer's targeting redaction.
    if not can_read_targeted_experiment(viewset.user_access_control, viewset.team_id, scanner):
        raise NotFound()
    return scanner
