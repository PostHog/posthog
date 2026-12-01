"""Decides if a write to one row goes to the credentials service."""

from posthog.integrations.rollout import ALL_KINDS, TeamGone, require_team_kinds


def mirror_allowed(team_id: int, kind: str) -> bool:
    """True when the team dual writes the kind, or when the team is gone.

    The rows of a deleted team are gone too, so their copies are deleted whatever the flag says.
    """
    try:
        kinds = require_team_kinds(team_id)
    except TeamGone:
        return True
    return ALL_KINDS in kinds or kind in kinds
