"""Links to an inbox report that PostHog writes into other surfaces.

Each link carries a `link_source` query param. The inbox reads it, records it on
`Inbox report opened`, and removes it from the address bar. The inbox filters already use `source`. The values must match
`INBOX_REPORT_LINK_SOURCES` in `frontend/inbox/inboxAnalytics.ts`.

A link can also carry a `link_action` query param. The inbox reads it once and removes it too.
"""

from enum import StrEnum
from uuid import UUID

from posthog.utils import absolute_uri


class ReportLinkSource(StrEnum):
    FIRST_REPORT_EMAIL = "first_report_email"
    MCP = "mcp"
    SLACK = "slack"
    SLACK_AUTOMATIC_DM = "slack_automatic_dm"
    SLACK_SCOUT = "slack_scout"
    SCOUT = "scout"
    GITHUB_COMMENT = "github_comment"
    GITHUB_PR = "github_pr"
    TRACKER = "tracker"
    SUPPORT = "support"
    TASK = "task"
    TODAY = "today"
    NOTE_MENTION = "note_mention"


class ReportLinkAction(StrEnum):
    # Opens the implementation choices of the report's Implement button.
    IMPLEMENT = "implement"


def _bare_report_path(team_id: int, report_id: str | UUID) -> str:
    return f"/project/{team_id}/inbox/reports/{report_id}"


def report_path(
    team_id: int, report_id: str | UUID, source: ReportLinkSource, action: ReportLinkAction | None = None
) -> str:
    path = f"{_bare_report_path(team_id, report_id)}?link_source={source.value}"
    return f"{path}&link_action={action.value}" if action else path


def build_report_url(
    team_id: int, report_id: str | UUID, source: ReportLinkSource, action: ReportLinkAction | None = None
) -> str:
    return absolute_uri(report_path(team_id, report_id, source, action))


def build_bare_report_url(team_id: int, report_id: str | UUID) -> str:
    """The report's URL without a `link_source`, for payloads that leave PostHog to a system we do not know."""
    return absolute_uri(_bare_report_path(team_id, report_id))


def build_notifications_settings_url(team_id: int) -> str:
    return absolute_uri(f"/project/{team_id}/settings/environment-self-driving#self-driving-notifications")
