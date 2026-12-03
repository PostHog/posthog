"""Who may export a session recording, and view its export, as exports asks through its source access declaration."""

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, cast

from django.db.models import Model

from posthog.session_recordings.models.session_recording import SessionRecording

from products.exports.backend.facade.contracts import SourceAccess

if TYPE_CHECKING:
    from products.access_control.backend.facade.user_access_control import UserAccessControl


def resolve_recording_access(
    sources: Collection[tuple[int, str]], user_access_control: "UserAccessControl"
) -> Mapping[tuple[int, str], SourceAccess]:
    """Viewer access per (team_id, session_id); a session with no recording row is left out, so exports treats it as unknown."""
    if not sources:
        return {}
    wanted = set(sources)
    rows = [
        row
        for row in SessionRecording.objects.filter(
            team_id__in={team_id for team_id, _ in wanted},
            session_id__in={session_id for _, session_id in wanted},
        )
        if (row.team_id, row.session_id) in wanted
    ]
    user_access_control.preload_object_access_controls(cast(list[Model], rows))
    return {
        (row.team_id, row.session_id): SourceAccess.ALLOWED
        if user_access_control.check_access_level_for_object(row, required_level="viewer")
        else SourceAccess.DENIED
        for row in rows
    }
