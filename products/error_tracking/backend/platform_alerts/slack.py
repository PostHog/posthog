import re
from typing import Final

from posthog.slack.channels import MAX_HEADER_CHARS, clip_text, context_block, section_block
from posthog.slack.formatting import escape_slack_mrkdwn

from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    AnnouncedTransition,
    MessageDetail,
    MessageImage,
    MessageLink,
    SlackMemberLookup,
    SlackMessageContent,
)
from products.error_tracking.backend.models import ErrorTrackingIssue
from products.error_tracking.backend.platform_alerts.wording import (
    ASSIGNEE_NAME_DETAIL,
    ASSIGNEE_USER_ID_DETAIL,
    ISSUE_DESCRIPTION_DETAIL,
    ISSUE_NAME_LABEL,
    MAX_METADATA_NAME_CHARS,
    PREVIOUS_ASSIGNEE_NAME_DETAIL,
    SEVERITY_DETAIL,
    STATUS_DETAIL,
    TRIGGER_LABEL,
    describe_transition,
)

_STATUS_EMOJI: Final[dict[ErrorTrackingIssue.Status, str]] = {
    ErrorTrackingIssue.Status.ACTIVE: "🔴",
    ErrorTrackingIssue.Status.RESOLVED: "🟢",
    ErrorTrackingIssue.Status.PENDING_RELEASE: "🟡",
    ErrorTrackingIssue.Status.ARCHIVED: "⚪",
    ErrorTrackingIssue.Status.SUPPRESSED: "⚫",
}

_TRIGGER_SUMMARIES: Final[dict[str, str]] = {
    "issue_created": "Issue created",
    "issue_reopened": "Issue reopened",
    "issue_assigned": "Issue assigned",
}
_SLACK_MEMBER_ID: Final = re.compile(r"[UW][A-Z0-9]{4,}")


def _change_summary(transition: AnnouncedTransition) -> str | None:
    trigger = transition.labels.get(TRIGGER_LABEL, "")
    summary = _TRIGGER_SUMMARIES.get(trigger)
    if trigger != "issue_assigned":
        return summary
    assignee = transition.source_detail.get(ASSIGNEE_NAME_DETAIL)
    if not isinstance(assignee, str) or not assignee.strip():
        return summary
    assignee = clip_text(assignee.strip(), MAX_METADATA_NAME_CHARS)
    previous = transition.source_detail.get(PREVIOUS_ASSIGNEE_NAME_DETAIL)
    if isinstance(previous, str) and previous.strip():
        previous = clip_text(previous.strip(), MAX_METADATA_NAME_CHARS)
        return f"Reassigned from {previous} to {assignee}"
    return f"Assigned to {assignee}"


def _issue_details(
    transition: AnnouncedTransition, status: ErrorTrackingIssue.Status | None
) -> tuple[MessageDetail, ...]:
    details: list[MessageDetail] = []
    severity = transition.source_detail.get(SEVERITY_DETAIL)
    if isinstance(severity, str) and severity in ErrorTrackingIssue.Severity.values:
        details.append(MessageDetail(label="Severity", value=ErrorTrackingIssue.Severity(severity).label))
    if status is not None:
        details.append(MessageDetail(label="Status", value=status.label))
    assignee = transition.source_detail.get(ASSIGNEE_NAME_DETAIL)
    if isinstance(assignee, str) and assignee.strip():
        details.append(MessageDetail(label="Assignee", value=clip_text(assignee.strip(), MAX_METADATA_NAME_CHARS)))
    return tuple(details)


def _metadata_text(
    detail: MessageDetail, transition: AnnouncedTransition, lookup_slack_member: SlackMemberLookup | None
) -> str:
    value = escape_slack_mrkdwn(detail.value)
    if detail.label == "Severity":
        return f"*{value} severity*"
    if detail.label == "Assignee" and transition.labels.get(TRIGGER_LABEL) == "issue_assigned" and lookup_slack_member:
        user_id = transition.source_detail.get(ASSIGNEE_USER_ID_DETAIL)
        if isinstance(user_id, str) and user_id.isdecimal() and len(user_id) <= 19:
            member_id = lookup_slack_member(int(user_id))
            if member_id and _SLACK_MEMBER_ID.fullmatch(member_id):
                return f"<@{member_id}>"
    return value


def render_error_tracking_slack_message(
    *,
    team_id: int,
    transition: AnnouncedTransition,
    alert_name: str,
    alert_url: str,
    project: MessageLink | None,
    image: MessageImage | None,
    lookup_slack_member: SlackMemberLookup | None = None,
) -> SlackMessageContent | None:
    if transition.kind not in (AlertEventKind.FIRING, AlertEventKind.APPEARED) or image is not None:
        return None
    summary = _change_summary(transition)
    if summary is None:
        return None

    source = describe_transition(project_id=team_id, transition=transition)
    if source.data_link is None:
        return None
    issue_name = transition.labels.get(ISSUE_NAME_LABEL, "").strip() or "Unnamed issue"
    raw_status = transition.source_detail.get(STATUS_DETAIL)
    status = ErrorTrackingIssue.Status(raw_status) if raw_status in ErrorTrackingIssue.Status.values else None
    emoji = f"{_STATUS_EMOJI[status]} " if status is not None else ""
    title = escape_slack_mrkdwn(clip_text(issue_name, MAX_HEADER_CHARS))
    title_block = section_block(f"{emoji}*<{source.data_link.url}|{title}>*")
    title_block["text"]["verbatim"] = True
    blocks = [title_block]

    fallback_parts = [summary, clip_text(issue_name, 500)]
    description = transition.source_detail.get(ISSUE_DESCRIPTION_DETAIL)
    if isinstance(description, str) and description:
        blocks.append({"type": "section", "text": {"type": "plain_text", "text": description}})
        fallback_parts.append(description)

    details = _issue_details(transition, status)
    if details:
        metadata = context_block(
            " · ".join(_metadata_text(detail, transition, lookup_slack_member) for detail in details)
        )
        metadata["elements"][0]["verbatim"] = True
        blocks.append(metadata)
        fallback_parts.extend(f"{detail.label}: {detail.value}" for detail in details)
    fallback_parts.append(f"Alert: {clip_text(alert_name, MAX_METADATA_NAME_CHARS)}")
    if project is not None:
        fallback_parts.append(f"Project: {clip_text(project.label, MAX_METADATA_NAME_CHARS)}")

    footer = context_block(f"{escape_slack_mrkdwn(summary)} · <{alert_url}|Alert settings>")
    footer["elements"][0]["verbatim"] = True
    blocks.append(footer)

    return SlackMessageContent(
        text=escape_slack_mrkdwn(" · ".join(fallback_parts)),
        parse="none",
        include_platform_context=False,
        blocks=blocks,
    )
