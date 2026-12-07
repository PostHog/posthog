"""Who may export a session recording, and view its export, as exports asks through its source access declaration."""

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING

from posthog.models import User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Subject
from products.authorization.backend.facade.enums import Action
from products.authorization.backend.presentation.resources import resource_for_object
from products.exports.backend.facade.contracts import SourceAccess
from products.session_replay.backend.models.session_recording import SessionRecording

if TYPE_CHECKING:
    from products.access_control.backend.facade.user_access_control import UserAccessControl


def resolve_recording_access(
    sources: Collection[tuple[int, str]], user_access_control: "UserAccessControl"
) -> Mapping[tuple[int, str], SourceAccess]:
    """Viewer access per (team_id, session_id); a session with no recording row is left out, so exports treats it as unknown."""
    wanted = set(sources)
    rows = [
        row
        for row in SessionRecording.objects.filter(
            team_id__in={team_id for team_id, _ in wanted},
            session_id__in={session_id for _, session_id in wanted},
        )
        if (row.team_id, row.session_id) in wanted
    ]
    if not rows:
        return {}
    user = user_access_control.user
    # A synthetic principal has no user id; the SDK then reads the current request's principal.
    subject = Subject(user_id=user.pk) if isinstance(user, User) and user.pk is not None else None
    with authorization.authorization_session():
        authorization.reuse_current_rules(user_access_control)
        allowed = authorization.check(
            [
                CheckRequest(
                    resource=resource_for_object(row, team=user_access_control.team),
                    action=Action.VIEW,
                    subject=subject,
                )
                for row in rows
            ]
        )
    return {
        (row.team_id, row.session_id): SourceAccess.ALLOWED if ok else SourceAccess.DENIED
        for row, ok in zip(rows, allowed, strict=True)
    }
