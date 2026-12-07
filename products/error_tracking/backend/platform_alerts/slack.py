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
    MessageImage,
    MessageLink,
    SlackMessageContent,
)
from products.error_tracking.backend.platform_alerts.wording import ISSUE_NAME_LABEL, TRIGGER_LABEL, describe_transition

_MAX_ISSUE_EXCERPT_CHARS: Final = 280
_MAX_METADATA_NAME_CHARS: Final = 80

_TRIGGER_SUMMARIES: Final[dict[str, str]] = {
    "issue_created": "A new issue was created.",
    "issue_reopened": "This issue was reopened.",
    "issue_assigned": "This issue was assigned.",
}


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

    context_parts = [f"Alert: <{alert_url}|{escape_slack_mrkdwn(clip_text(alert_name, _MAX_METADATA_NAME_CHARS))}>"]
    fallback_parts = [
        f"{summary} {clip_text(issue_name, 500)}",
        f"Alert: {clip_text(alert_name, _MAX_METADATA_NAME_CHARS)}",
    ]
    if project is not None:
        context_parts.append(
            f"Project: <{project.url}|{escape_slack_mrkdwn(clip_text(project.label, _MAX_METADATA_NAME_CHARS))}>"
        )
        fallback_parts.append(f"Project: {clip_text(project.label, _MAX_METADATA_NAME_CHARS)}")
    metadata = context_block(" · ".join(context_parts))
    metadata["elements"][0]["verbatim"] = True

    return SlackMessageContent(
        text=escape_slack_mrkdwn(" · ".join(fallback_parts)),
        blocks=[
            header_block(issue_name),
            body_block,
            metadata,
            actions_block([SlackButton(text=description.data_link.label, url=description.data_link.url)]),
        ],
    )
