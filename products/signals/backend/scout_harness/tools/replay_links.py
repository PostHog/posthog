"""Finds the replay links in scout-written text that name a recording the project does not have.

A scout copies a session id from a tool result into a markdown link, and a model can change the id
when it copies it. The inbox then shows "recording not found" for that link. Evidence cannot be
corrected after it is written, because `edit_report` only appends evidence. So the report and
signal tools refuse the write before anything is stored, and the error names each id, so the scout
can correct the link in the same run.
"""

from __future__ import annotations

import re
import logging
from collections.abc import Iterable, Sequence

from posthog.models import Team
from posthog.session_recordings.queries.session_replay_events import SessionReplayEvents

logger = logging.getLogger(__name__)

# Matches the single-recording path `/project/<id>/replay/<session_id>`, with or without a host. The
# lookahead stops a match on a deeper path such as `/replay/playlists/<id>`.
_REPLAY_LINK = re.compile(
    r"/project/(?P<project_id>\d+)/replay/(?P<session_id>[^/?#\s()\[\]<>\"'`]+)(?=[?#\s()\[\]<>\"'`]|$)"
)
# A bare URL at the end of a sentence carries the sentence punctuation into the match.
_TRAILING_PUNCTUATION = ".,;:!"


def replay_session_ids(project_id: int, texts: Iterable[str | None]) -> list[str]:
    """The session ids that replay links to `project_id` name in `texts`, in first-seen order."""
    session_ids: dict[str, None] = {}
    for text in texts:
        if not text:
            continue
        for match in _REPLAY_LINK.finditer(text):
            if int(match["project_id"]) != project_id:
                continue
            session_id = match["session_id"].rstrip(_TRAILING_PUNCTUATION)
            # Replay routes such as `/replay/home` or `/replay/settings` have no digit. A session id
            # that an SDK makes has digits.
            if any(character.isdigit() for character in session_id):
                session_ids[session_id] = None
    return list(session_ids)


def missing_replay_session_ids(team: Team, texts: Iterable[str | None]) -> list[str]:
    """The session ids that replay links in `texts` name and that no recording in the team's project
    matches. A recording past its retention or deleted counts as missing, because the player cannot
    open it either.

    Returns an empty list when the lookup fails, because a ClickHouse error must not refuse a report
    that is otherwise valid."""
    session_ids = replay_session_ids(team.project_id, texts)
    if not session_ids:
        return []
    missing = set(session_ids)
    try:
        # The link names the project, and a project can hold more than one environment. Check the
        # team first, so a project with one environment costs one query.
        environments = [team, *Team.objects.filter(project_id=team.project_id).exclude(id=team.id)]
        for environment in environments:
            found = SessionReplayEvents().batch_exists(sorted(missing), environment)
            missing -= {session_id for session_id, exists in found.items() if exists}
            if not missing:
                break
    except Exception:
        logger.warning("signals_scout: replay link check failed", exc_info=True, extra={"team_id": team.id})
        return []
    return [session_id for session_id in session_ids if session_id in missing]


def missing_recordings_message(session_ids: Sequence[str]) -> str:
    return (
        f"The text links session recordings that this project does not have: {', '.join(session_ids)}. "
        "Nothing was written. Copy each session id again from the tool result that returned it, "
        "or remove the link, then send the call again."
    )
