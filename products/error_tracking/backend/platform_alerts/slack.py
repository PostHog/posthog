from typing import Final

from posthog.slack.channels import (
    MAX_HEADER_CHARS,
    MAX_SECTION_CHARS,
    SlackButton,
    actions_block,
    clip_text,
    context_block,
    header_block,
    section_block,
)
from posthog.slack.formatting import escape_slack_mrkdwn

from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    AnnouncedTransition,
    MessageDetail,
    MessageImage,
    MessageLink,
    SlackMessageContent,
)
from products.error_tracking.backend.models import ErrorTrackingIssue
from products.error_tracking.backend.platform_alerts.wording import (
    ASSIGNEE_NAME_DETAIL,
    ISSUE_NAME_LABEL,
    MAX_METADATA_NAME_CHARS,
    SEVERITY_DETAIL,
    TRIGGER_LABEL,
    describe_transition,
    spike_summary,
)

_MAX_ISSUE_EXCERPT_CHARS: Final = 280

_TRIGGER_SUMMARIES: Final[dict[str, str]] = {
    "issue_created": "A new issue was created.",
    "issue_reopened": "This issue was reopened.",
    "issue_assigned": "This issue was assigned.",
    "issue_spiking": "This issue is spiking.",
}


def _issue_details(transition: AnnouncedTransition) -> tuple[MessageDetail, ...]:
    details: list[MessageDetail] = []
    spike = spike_summary(transition.source_detail)
    if spike:
        details.append(MessageDetail(label="Spike", value=spike))
    severity = transition.source_detail.get(SEVERITY_DETAIL)
    if isinstance(severity, str) and severity in ErrorTrackingIssue.Severity.values:
        details.append(MessageDetail(label="Severity", value=ErrorTrackingIssue.Severity(severity).label))
    assignee = transition.source_detail.get(ASSIGNEE_NAME_DETAIL)
    if isinstance(assignee, str) and assignee.strip():
        details.append(MessageDetail(label="Assignee", value=clip_text(assignee.strip(), MAX_METADATA_NAME_CHARS)))
    return tuple(details)


def render_error_tracking_slack_message(
    *,
    team_id: int,
    transition: AnnouncedTransition,
    alert_name: str,
    alert_url: str,
    project: MessageLink | None,
    image: MessageImage | None,
) -> SlackMessageContent | None:
    if transition.kind not in (AlertEventKind.FIRING, AlertEventKind.APPEARED) or image is not None:
        return None
    summary = _TRIGGER_SUMMARIES.get(transition.labels.get(TRIGGER_LABEL, ""))
    if summary is None:
        return None

    description = describe_transition(project_id=team_id, transition=transition)
    if description.data_link is None:
        return None
    issue_name = transition.labels.get(ISSUE_NAME_LABEL, "").strip() or "Unnamed issue"
    body = summary
    if len(issue_name) > MAX_HEADER_CHARS:
        # Escaping can expand each character fivefold; the summary must still fit in the section.
        title_limit = min(_MAX_ISSUE_EXCERPT_CHARS, (MAX_SECTION_CHARS - len(summary) - 2) // 5)
        body += f"\n\n{escape_slack_mrkdwn(clip_text(issue_name, title_limit))}"
    body_block = section_block(body)
    body_block["text"]["verbatim"] = True

    context_parts = [f"Alert: <{alert_url}|{escape_slack_mrkdwn(clip_text(alert_name, MAX_METADATA_NAME_CHARS))}>"]
    fallback_parts = [f"{summary} {clip_text(issue_name, 500)}"]
    issue_metadata: list[str] = []
    for detail in _issue_details(transition):
        issue_metadata.append(f"{detail.label}: {escape_slack_mrkdwn(detail.value)}")
        fallback_parts.append(f"{detail.label}: {detail.value}")
    issue_metadata_blocks = []
    if issue_metadata:
        issue_context = context_block(" · ".join(issue_metadata))
        issue_context["elements"][0]["verbatim"] = True
        issue_metadata_blocks.append(issue_context)
    fallback_parts.append(f"Alert: {clip_text(alert_name, MAX_METADATA_NAME_CHARS)}")
    if project is not None:
        context_parts.append(
            f"Project: <{project.url}|{escape_slack_mrkdwn(clip_text(project.label, MAX_METADATA_NAME_CHARS))}>"
        )
        fallback_parts.append(f"Project: {clip_text(project.label, MAX_METADATA_NAME_CHARS)}")
    metadata = context_block(" · ".join(context_parts))
    metadata["elements"][0]["verbatim"] = True

    return SlackMessageContent(
        text=escape_slack_mrkdwn(" · ".join(fallback_parts)),
        parse="none",
        blocks=[
            header_block(issue_name),
            body_block,
            *issue_metadata_blocks,
            metadata,
            actions_block([SlackButton(text=description.data_link.label, url=description.data_link.url)]),
        ],
    )
