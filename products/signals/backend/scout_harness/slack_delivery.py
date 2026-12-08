from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Literal, TypeVar
from urllib.parse import quote

from django.conf import settings
from django.db.models import QuerySet
from django.utils import timezone

import structlog
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse, WebClient

from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationRecord
from posthog.models.integration import SlackIntegration
from posthog.models.team.team import Team
from posthog.redis import get_client
from posthog.slack.channels import is_shared_channel
from posthog.slack.formatting import channel_id_from_target, escape_slack_mrkdwn
from posthog.slack.markdown import SLACK_MARKDOWN_TEXT_MAX_LEN, slack_markdown_block

from products.signals.backend.assignment_flags import assignment_side_effects_allowed
from products.signals.backend.models import (
    SignalReport,
    SignalReportSlackThread,
    SignalScoutEmission,
    SignalScoutMessage,
    SignalScoutMessageDelivery,
    SignalScoutRun,
)
from products.signals.backend.report_urls import ReportLinkSource, build_report_url
from products.signals.backend.scout_harness.message_routes import (
    UNSENDABLE_REPORT_STATUSES,
    find_message_route,
    scout_send_message_enabled,
)
from products.signals.backend.scout_harness.scout_naming import scout_display_name
from products.signals.backend.scout_harness.slack_charts import (
    ChartRenderBudget,
    build_scout_report_chart_blocks,
    has_chart_blocks,
    new_chart_render_budget,
    strip_chart_blocks,
)
from products.signals.backend.slack_formatting import (
    bare_misleading_link_labels,
    chunk_slack_text,
    defuse_slack_tokens,
    group_segments_to_limit,
    prepare_slack_markdown,
    split_markdown_by_headings,
    strip_chart_references,
    truncate_slack_text,
)
from products.signals.backend.slack_report_threads import (
    ScoutReportSlackMessage,
    record_report_slack_thread,
    record_scout_report_slack_replies,
    scout_report_slack_message,
)
from products.slack_app.backend.facade.api import slack_followup_invite

logger = structlog.get_logger(__name__)

_MESSAGE_TOO_LONG_ERROR_CODE = "msg_blocks_too_long"
_PERMANENT_SLACK_ERROR_CODES = frozenset(
    {
        "account_inactive",
        "cannot_dm_bot",
        "channel_not_found",
        "ekm_access_denied",
        "invalid_auth",
        "is_archived",
        "messages_tab_disabled",
        "missing_scope",
        # Permanent only once `_send_shortening_markdown` has resent the message with less text:
        # a retry rebuilds the same payload from the same report, so it can only fail again.
        _MESSAGE_TOO_LONG_ERROR_CODE,
        "not_authed",
        "not_in_channel",
        "org_login_required",
        "restricted_action",
        "token_revoked",
        "user_not_found",
    }
)

# Slack fetches every `image_url` itself while it renders the message, and rejects the whole message
# with one of these when it cannot reach one. Neither code is permanent, so a chart Slack cannot
# fetch would otherwise retry and then drop a report that used to post as text.
_BLOCK_REJECTION_ERROR_CODES = frozenset({"invalid_blocks", "invalid_blocks_format"})
# chat.update answers with one of these when the earlier message is gone or can no longer change.
# The delivery then posts a new message, as it did before the first post.
_STALE_MESSAGE_ERROR_CODES = frozenset(
    {"message_not_found", "cant_update_message", "edit_window_closed", "channel_not_found", "is_inactive"}
)
# Slack does not say how far over its markdown budget a rejected message went, so the resend keeps
# half of the budget.
_SHORTENED_MARKDOWN_TEXT_MAX_LEN = SLACK_MARKDOWN_TEXT_MAX_LEN // 2
_SCOUT_SLACK_REPLY_PACE_SECONDS = 1

_SlackResult = TypeVar("_SlackResult")

ScoutSlackOutputType = Literal["finding", "report", "message"]
ScoutSlackReplyRetryScheduler = Callable[[int, list[list[dict]], int, str, str], None]

# Each member gets an individual DM (a group DM would need the `mpim:write` scope the Slack app
# doesn't request), so this bounds the per-output Slack API fan-out.
MAX_SCOUT_SLACK_DM_TARGETS = 5

# A report only reaches Slack while it is surfaced. Checked both before enqueue and again just
# before posting, since chart rendering can hold the worker long enough for the report to change.
DELIVERABLE_REPORT_STATUSES = frozenset((SignalReport.Status.READY, SignalReport.Status.PENDING_INPUT))

# Bound on the note snapshot a note-only edit carries through the Celery payload. A note past this
# is clipped before Slack's own markdown-block cap applies; the report keeps the full note either
# way.
MAX_SLACK_NOTE_SNAPSHOT_LEN = 6000

_SCOUT_INVITE_UTM_TAGS = "utm_source=posthog&utm_campaign=scout_report&utm_medium=slack"
# A destination where a scout posts every day would otherwise show the same reply invite under every
# post. After one post carries it, later new posts to that destination leave it out for this long.
_SCOUT_INVITE_INTERVAL_SECONDS = 7 * 24 * 60 * 60


@dataclass(frozen=True)
class ScoutSlackDestination:
    integration_id: int
    # Conversation targets in the picker's `id|name` composite form: a single channel (`C…|#name`)
    # or one or more members to DM individually (`U…|@name`) — Slack's chat.postMessage accepts
    # either id as its `channel` argument, opening the DM for a member id.
    targets: tuple[str, ...]
    thread_reports: bool = True


class ScoutSlackPermanentDeliveryError(RuntimeError):
    def __init__(self, message: str, *, error_code: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def get_scout_slack_destination(output_destinations: object) -> ScoutSlackDestination | None:
    """Return an active Slack destination from persisted config, tolerating malformed legacy data."""
    if not isinstance(output_destinations, dict):
        return None
    slack = output_destinations.get("slack")
    if not isinstance(slack, dict):
        return None
    integration_id = slack.get("integration_id")
    if not isinstance(integration_id, int) or isinstance(integration_id, bool) or integration_id < 1:
        return None
    # Threading is the default, so only an explicit `false` turns it off.
    thread_reports = slack.get("thread_reports") is not False
    channel = slack.get("channel")
    if isinstance(channel, str) and channel.strip():
        return ScoutSlackDestination(
            integration_id=integration_id, targets=(channel.strip(),), thread_reports=thread_reports
        )
    users = slack.get("users")
    if not isinstance(users, list):
        return None
    targets = tuple(dict.fromkeys(user.strip() for user in users if isinstance(user, str) and user.strip()))
    if not targets:
        return None
    return ScoutSlackDestination(
        integration_id=integration_id,
        targets=targets[:MAX_SCOUT_SLACK_DM_TARGETS],
        thread_reports=thread_reports,
    )


def slack_api_error_code(exc: SlackApiError) -> str | None:
    error_code = exc.response.get("error") if exc.response else None
    return error_code if isinstance(error_code, str) else None


def _slack_retry_after_seconds(exc: Exception) -> int | None:
    """Return Slack's retry delay, bounded by the delivery task's one-hour limit."""
    if not isinstance(exc, SlackApiError) or slack_api_error_code(exc) != "ratelimited" or exc.response is None:
        return None
    headers = exc.response.headers or {}
    raw_value = headers.get("Retry-After") or headers.get("retry-after")
    try:
        retry_after = int(raw_value) if raw_value is not None else None
    except (TypeError, ValueError):
        return None
    return min(retry_after, 3600) if retry_after is not None and retry_after > 0 else None


def _scout_invite_footer(integration: IntegrationRecord, *, scout_team_id: int, channel_id: str) -> list[dict]:
    """The follow-up invite footer, when the Slack connection uses the scout's environment.

    A mention is answered from the connected project, so a connection pointing somewhere else would
    answer the follow-up from data the reader never asked about. Better to say nothing.

    The invite is the shared report footer, so an install that lacks the scopes the bot needs is
    offered the setup link instead of a mention nothing would answer.
    """
    if integration.team_id != scout_team_id:
        logger.info(
            "scout_slack_followup_reply_skipped_environment_mismatch",
            scout_team_id=scout_team_id,
            integration_team_id=integration.team_id,
            channel=channel_id,
        )
        return []
    # Consent is enforced before a scout report is generated, so the report this footer closes is
    # already the nudge the AI gate exists to withhold.
    invite = slack_followup_invite(integration, utm_tags=_SCOUT_INVITE_UTM_TAGS, ai_enabled=True)
    return [invite] if invite is not None else []


def _scout_invite_key(integration_id: int, channel_id: str) -> str:
    return f"signals_scout:slack_reply_invite:{integration_id}:{channel_id}"


def _scout_invite_due(integration_id: int, channel_id: str) -> bool:
    """Fails open: an unreadable marker means invite, since a repeated invite beats a destination that
    never sees one."""
    try:
        return not get_client().exists(_scout_invite_key(integration_id, channel_id))
    except Exception:
        logger.warning("signals_scout.slack_reply_invite_read_failed", channel=channel_id, exc_info=True)
        return True


def _mark_scout_invite_posted(integration_id: int, channel_id: str) -> None:
    try:
        get_client().set(_scout_invite_key(integration_id, channel_id), "1", ex=_SCOUT_INVITE_INTERVAL_SECONDS)
    except Exception:
        logger.warning("signals_scout.slack_reply_invite_mark_failed", channel=channel_id, exc_info=True)


def _new_post_invite_footer(integration: IntegrationRecord, *, scout_team_id: int, channel_id: str) -> list[dict]:
    """The invite footer for a new post, or nothing when this destination saw the invite recently.

    The caller marks the destination with `_mark_scout_invite_posted` only after Slack accepts the
    post, so a failed post does not use up the invite."""
    if not _scout_invite_due(integration.id, channel_id):
        return []
    return _scout_invite_footer(integration, scout_team_id=scout_team_id, channel_id=channel_id)


def _report_lead_invite_footer(
    integration: IntegrationRecord,
    *,
    scout_team_id: int,
    channel_id: str,
    existing: ScoutReportSlackMessage | None,
    edit_note: str | None,
) -> list[dict]:
    """The invite footer for a report's channel message.

    An update in place keeps the invite the message was first posted with, so the invite does not
    appear or disappear when the report is edited. A note-only update follows the report's own post,
    so it never repeats the invite."""
    if existing is not None:
        if not existing.has_reply_invite:
            return []
        return _scout_invite_footer(integration, scout_team_id=scout_team_id, channel_id=channel_id)
    if edit_note is not None:
        return []
    return _new_post_invite_footer(integration, scout_team_id=scout_team_id, channel_id=channel_id)


def _scout_name(run: SignalScoutRun) -> str:
    config = run.scout_config
    return scout_display_name(skill_name=run.skill_name, display_name=config.display_name if config else None)


def find_project_slack_integration(*, integration_id: int, project_id: int) -> IntegrationRecord | None:
    # Scout configs are project-level, so a Slack integration from any environment of the project is valid.
    for team_id in Team.objects.filter(project_id=project_id).values_list("id", flat=True):
        try:
            return IntegrationManager.slack.oauth.get(team_id, integration_id)
        except IntegrationNotFound:
            continue
    return None


def _slack_integration_for_project(*, integration_id: int, project_id: int) -> IntegrationRecord:
    integration = find_project_slack_integration(integration_id=integration_id, project_id=project_id)
    if integration is None:
        raise ScoutSlackPermanentDeliveryError(
            "The configured Slack integration no longer exists on this project",
            error_code="integration_not_found",
        )
    return integration


def _ensure_dm_recipient_eligible(slack: SlackIntegration, target_id: str) -> None:
    """Re-resolve a DM recipient's eligibility at send time.

    Config validation only checks the ID shape, so an API/MCP caller can persist any well-formed
    member ID, and a member who was eligible at config time can later become a guest or leave.
    `get_user_by_id` applies the same eligibility rules as the picker (no bots, guests, or
    members from outside the connected workspace), so an ineligible recipient fails permanently
    here instead of leaking internal output.
    """
    if not target_id.startswith(("U", "W")):
        return
    if slack.get_user_by_id(target_id) is None:
        raise ScoutSlackPermanentDeliveryError(
            "The configured Slack member can no longer receive scout output",
            error_code="recipient_not_eligible",
        )


def _slack_channel_id(channel: str) -> str:
    channel_id = channel_id_from_target(channel)
    if not channel_id:
        raise ScoutSlackPermanentDeliveryError(
            "The configured Slack channel is empty",
            error_code="channel_missing",
        )
    return channel_id


def build_scout_slack_message(emission: SignalScoutEmission) -> tuple[list[dict], str]:
    """Render a direct scout finding, with its description delivered as Markdown."""
    scout_name = _scout_name(emission.scout_run)
    blocks: list[dict] = [
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": f"*Scout · {escape_slack_mrkdwn(scout_name)}*"}],
        }
    ]

    rendered_description = prepare_slack_markdown(emission.description.strip())
    if rendered_description:
        blocks.append(slack_markdown_block(rendered_description))

    details: list[str] = []
    if emission.severity:
        details.append(escape_slack_mrkdwn(emission.severity))
    if emission.tags:
        safe_tags = [escape_slack_mrkdwn(str(tag)).replace("`", "'") for tag in emission.tags[:5]]
        details.append(" ".join(f"`{tag}`" for tag in safe_tags))
    if details:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": " · ".join(details)}]})

    skill_segment = quote(emission.scout_run.skill_name, safe="")
    finding_segment = quote(emission.finding_id, safe="")
    finding_url = (
        f"{settings.SITE_URL.rstrip('/')}/project/{emission.team_id}/inbox/scouts/{skill_segment}/{finding_segment}"
    )
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "View signal in PostHog"},
                    "url": finding_url,
                }
            ],
        }
    )

    first_line = emission.description.strip().splitlines()[0] if emission.description.strip() else "New signal"
    fallback = f"Scout · {escape_slack_mrkdwn(scout_name)}: {escape_slack_mrkdwn(first_line[:200])}"
    return blocks, fallback


def post_scout_emission_to_slack(
    emission: SignalScoutEmission,
    *,
    delivery_id: str,
    integration_id: int,
    channel: str,
) -> None:
    integration = _slack_integration_for_project(
        integration_id=integration_id,
        project_id=emission.team.project_id,
    )
    channel_id = _slack_channel_id(channel)

    blocks, fallback = build_scout_slack_message(emission)
    invite = _new_post_invite_footer(integration, scout_team_id=emission.team_id, channel_id=channel_id)
    blocks.extend(invite)
    slack = SlackIntegration(integration, source="signals_scout")
    client = slack.client
    try:
        _ensure_dm_recipient_eligible(slack, channel_id)
        _send_shortening_markdown(
            lambda message_blocks: client.chat_postMessage(
                channel=channel_id,
                blocks=message_blocks,
                text=fallback,
                # The queue derives one delivery_id per recipient, so each DM keeps its own
                # Slack idempotency key instead of every recipient sharing the emission id.
                client_msg_id=delivery_id,
                unfurl_links=False,
                unfurl_media=False,
            ),
            blocks,
            delivery_id=delivery_id,
        )
    except SlackApiError as exc:
        error_code = slack_api_error_code(exc)
        if error_code in _PERMANENT_SLACK_ERROR_CODES:
            raise ScoutSlackPermanentDeliveryError(
                f"Slack rejected the scout finding with {error_code}",
                error_code=error_code,
            ) from exc
        raise
    if invite:
        _mark_scout_invite_posted(integration.id, channel_id)


def _shorten_markdown_blocks(blocks: list[dict]) -> list[dict]:
    return [
        {**block, "text": truncate_slack_text(block["text"], _SHORTENED_MARKDOWN_TEXT_MAX_LEN)}
        if block.get("type") == "markdown" and isinstance(block.get("text"), str)
        else block
        for block in blocks
    ]


def _send_shortening_markdown(
    send: Callable[[list[dict]], _SlackResult], blocks: list[dict], *, delivery_id: str
) -> _SlackResult:
    """Send the blocks, and send them again with shorter markdown if Slack says they are too long.

    Slack counts its markdown budget in its own way, so text inside our budget can still go over.
    The report link stays in the message, so a reader still reaches the full text in PostHog."""
    try:
        return send(blocks)
    except SlackApiError as exc:
        shortened = _shorten_markdown_blocks(blocks)
        if slack_api_error_code(exc) != _MESSAGE_TOO_LONG_ERROR_CODE or shortened == blocks:
            raise
        logger.warning("signals_scout.slack_message_shortened", delivery_id=delivery_id)
        return send(shortened)


def _scout_post_context_block(kind: str, scout_name: str, *details: str) -> dict:
    """The first line of a scout post: what kind of post it is, in bold, then the scout that sent it."""
    parts = [f"*{kind}*", f"Scout · {escape_slack_mrkdwn(scout_name)}", *(escape_slack_mrkdwn(d) for d in details)]
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": " · ".join(parts)}]}


def _report_header(report: SignalReport) -> str:
    title = " ".join((report.title or "").split()) or "New scout report"
    return title if len(title) <= 150 else title[:147].rstrip() + "..."


def _report_link_block(report: SignalReport) -> dict:
    report_url = build_report_url(report.team_id, report.id, ReportLinkSource.SLACK_SCOUT)
    return {
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "View report"},
                "url": report_url,
            }
        ],
    }


def build_scout_report_slack_message(
    report: SignalReport,
    run: SignalScoutRun,
    *,
    delivery_id: str | None = None,
    render_budget: ChartRenderBudget | None = None,
) -> tuple[list[dict], str]:
    scout_name = _scout_name(run)
    header = _report_header(report)
    blocks: list[dict] = [
        _scout_post_context_block("New report", scout_name),
        {"type": "header", "text": {"type": "plain_text", "text": header}},
    ]

    # Chart links in the prose still reduce to their label; the charts themselves follow the prose
    # as image blocks, the way the inbox places charts the summary doesn't reference inline.
    summary_text = strip_chart_references((report.summary or "").strip())
    rendered_summary = prepare_slack_markdown(summary_text)
    if rendered_summary:
        blocks.append(slack_markdown_block(rendered_summary))

    # `render_budget` shares one render allowance across a delivery's initial build and any rebuild.
    blocks.extend(build_scout_report_chart_blocks(report, run, delivery_id=delivery_id, budget=render_budget))
    blocks.append(_report_link_block(report))
    fallback = f"Scout · {escape_slack_mrkdwn(scout_name)}: {escape_slack_mrkdwn(header[:200])}"
    return blocks, fallback


def _report_summary_chunks(report: SignalReport) -> list[str]:
    """Split the report summary into one chunk of Markdown per section.

    Called only for a threaded delivery. The first chunk leads the channel and each later one
    becomes a reply, so the thread mirrors the report's outline at any length. Length is not the
    test: a typical digest fits inside one Slack block, so a length test leaves it as one wall of
    text. A section is opened by a Markdown heading or a bold label, so the summary threads whether
    the scout wrote `## Evidence` or `**Evidence**`. A summary with neither has no seam and stays
    one chunk. A summary with more sections than `MAX_THREAD_SEGMENTS` has them grouped, so one
    delivery cannot post a reply per paragraph of a malformed report. A section too long for one
    Slack block is hard-chunked on its line ends. The split runs after `strip_chart_references`
    so a chart link never straddles two messages."""
    summary_text = strip_chart_references((report.summary or "").strip())
    chunks: list[str] = []
    for segment in group_segments_to_limit(split_markdown_by_headings(summary_text)):
        rendered_segment = defuse_slack_tokens(segment.strip())
        if not rendered_segment:
            continue
        chunks.extend(chunk_slack_text(rendered_segment, SLACK_MARKDOWN_TEXT_MAX_LEN))
    return chunks


# A content edit made through the scout's edit tool enqueues a fresh full delivery of the report.
# The latest such delivery is recorded so an older one can yield to it, instead of both posting the
# same edited report. Scoped to the destination as well as the report: two scouts editing one report
# into different channels are not competing, and a report-only marker would let either silence the
# other's channel entirely.
_LATEST_REPORT_DELIVERY_TTL_SECONDS = 24 * 60 * 60


def _latest_report_delivery_key(report_id: str, integration_id: int, channel: str) -> str:
    # The resolved channel id, so two configs naming one channel differently share a marker.
    channel_id = channel_id_from_target(channel)
    return f"signals_scout:slack_report_latest_delivery:{report_id}:{integration_id}:{channel_id}"


def _decoded_marker(latest: object) -> str | None:
    if latest is None:
        return None
    return latest.decode() if isinstance(latest, bytes) else str(latest)


def mark_latest_scout_report_delivery(report_id: str, delivery_id: str, integration_id: int, channel: str) -> None:
    try:
        get_client().set(
            _latest_report_delivery_key(report_id, integration_id, channel),
            delivery_id,
            ex=_LATEST_REPORT_DELIVERY_TTL_SECONDS,
        )
    except Exception:
        logger.warning("signals_scout.slack_report_latest_delivery_mark_failed", report_id=report_id, exc_info=True)


def clear_latest_scout_report_delivery(report_id: str, delivery_id: str, integration_id: int, channel: str) -> None:
    """Drop this delivery's claim on the report, for an enqueue that never reached the broker.

    A marker naming a task that will never run would silence every later delivery of the report for
    the marker's whole TTL. Only clears a marker still holding this delivery's id, so a newer claim
    written in between survives; losing that race costs a duplicate message, never the report."""
    try:
        client = get_client()
        key = _latest_report_delivery_key(report_id, integration_id, channel)
        if _decoded_marker(client.get(key)) == delivery_id:
            client.delete(key)
    except Exception:
        logger.warning("signals_scout.slack_report_latest_delivery_clear_failed", report_id=report_id, exc_info=True)


def _newer_report_delivery_queued(report_id: str, delivery_id: str, integration_id: int, channel: str) -> bool:
    """Fails open: an unreadable marker means post, since a duplicate message beats a lost report.

    The decode is inside the guard on purpose: a marker holding bytes that are not UTF-8 must read as
    absent, not raise into the delivery task, which would retry and then drop the report."""
    try:
        latest_id = _decoded_marker(get_client().get(_latest_report_delivery_key(report_id, integration_id, channel)))
    except Exception:
        logger.warning("signals_scout.slack_report_latest_delivery_read_failed", report_id=report_id, exc_info=True)
        return False
    if latest_id is None:
        return False
    return latest_id != delivery_id


@frozen
class ScoutReportThreadMessages:
    """A report delivery's Slack messages: the channel lead plus its ordered thread replies.

    An unthreaded delivery has no replies."""

    lead_blocks: list[dict]
    fallback: str
    reply_blocks: list[list[dict]]


def build_scout_report_thread_slack_messages(
    report: SignalReport,
    run: SignalScoutRun,
    *,
    delivery_id: str | None = None,
    render_budget: ChartRenderBudget | None = None,
) -> ScoutReportThreadMessages:
    """Render a report as a channel lead plus one reply per remaining summary chunk.

    The lead carries the scout name, the report title, the first summary chunk, the charts, and the
    report link. Every later chunk becomes a threaded reply, so the channel shows a short lead and
    the thread holds the report's sections in order, with nothing clipped at the block's cap. A
    summary that opens with a heading puts that first section in the lead, so the channel never
    shows a title-only stub."""
    scout_name = _scout_name(run)
    header = _report_header(report)
    lead_blocks: list[dict] = [
        _scout_post_context_block("New report", scout_name),
        {"type": "header", "text": {"type": "plain_text", "text": header}},
    ]

    chunks = _report_summary_chunks(report)
    if chunks:
        lead_blocks.append(slack_markdown_block(chunks[0]))
    # Charts ride the lead rather than a reply: the lead is the message the channel sees, and the
    # replies only carry the summary's tail for anyone who opens the thread.
    lead_blocks.extend(build_scout_report_chart_blocks(report, run, delivery_id=delivery_id, budget=render_budget))
    lead_blocks.append(_report_link_block(report))

    reply_blocks = [[slack_markdown_block(chunk)] for chunk in chunks[1:]]
    fallback = f"Scout · {escape_slack_mrkdwn(scout_name)}: {escape_slack_mrkdwn(header[:200])}"
    return ScoutReportThreadMessages(lead_blocks=lead_blocks, fallback=fallback, reply_blocks=reply_blocks)


def build_scout_report_note_slack_message(
    report: SignalReport, run: SignalScoutRun, note: str
) -> tuple[list[dict], str]:
    """Render an edit that added to a report — a note, fresh evidence, or both — as the addition itself.

    Such an edit leaves the title and summary the report message shows unchanged, so re-sending
    `build_scout_report_slack_message` would post a message identical to the one already in the
    channel. The addition is what's new, so that's what gets delivered."""
    scout_name = _scout_name(run)
    header = _report_header(report)
    blocks: list[dict] = [
        _scout_post_context_block("Update to a report", scout_name),
        {"type": "header", "text": {"type": "plain_text", "text": header}},
    ]

    note_text = strip_chart_references(note.strip())
    rendered_note = prepare_slack_markdown(note_text)
    if rendered_note:
        blocks.append(slack_markdown_block(rendered_note))

    blocks.append(_report_link_block(report))
    fallback = f"Scout · {escape_slack_mrkdwn(scout_name)} posted an update on: {escape_slack_mrkdwn(header[:200])}"
    return blocks, fallback


def _post_scout_report_thread_replies(
    client: object,
    *,
    channel_id: str,
    thread_ts: object,
    delivery_id: str,
    reply_blocks: list[list[dict]],
    fallback: str,
    schedule_retry: ScoutSlackReplyRetryScheduler,
    chunk_offset: int = 0,
    conversation: str | None = None,
    reply_ts: list[str] | None = None,
    record_reply_ts: Callable[[list[str]], None] | None = None,
) -> None:
    """Post the remaining summary chunks as threaded replies under an already-delivered lead.

    A chunk whose reply is already in the thread (`reply_ts`) updates that reply in place, and
    replies past the last chunk are deleted, so a re-delivered report does not repeat its thread.
    `conversation` is the channel Slack posted into, which chat.update needs for a direct message.

    Best-effort per reply: the lead already carries the report link, so a failed chunk logs and the
    delivery still succeeds rather than re-posting the lead on retry."""
    if not isinstance(thread_ts, str) or not thread_ts:
        return
    known_ts = list(reply_ts or [])
    update_channel = conversation or channel_id

    def _post_reply(index: int, blocks: list[dict]) -> str:
        existing_ts = known_ts[index] if index < len(known_ts) else ""
        if existing_ts:
            try:
                client.chat_update(  # type: ignore[attr-defined]
                    channel=update_channel, ts=existing_ts, blocks=blocks, text=fallback
                )
                return existing_ts
            except SlackApiError as exc:
                if slack_api_error_code(exc) not in _STALE_MESSAGE_ERROR_CODES:
                    raise
        response = client.chat_postMessage(  # type: ignore[attr-defined]
            channel=channel_id,
            thread_ts=thread_ts,
            blocks=blocks,
            text=fallback,
            # Slack rejects a client_msg_id that is not a UUID, and this loop swallows the
            # error, so a plain `id:index` string costs every reply silently. The `reply`
            # infix keeps the derivation clear of the one the DM fan-out uses for extra
            # recipients (`<delivery_id>:<index>`), which would otherwise collide.
            client_msg_id=str(uuid.uuid5(uuid.NAMESPACE_OID, f"{delivery_id}:reply:{index}")),
            unfurl_links=False,
            unfurl_media=False,
        )
        posted_ts = response.get("ts") if hasattr(response, "get") else None
        return posted_ts if isinstance(posted_ts, str) else ""

    def _remember(index: int, ts: str) -> None:
        if index >= len(known_ts):
            known_ts.extend([""] * (index + 1 - len(known_ts)))
        known_ts[index] = ts

    def _record() -> None:
        if record_reply_ts is not None:
            record_reply_ts(known_ts)

    for index, blocks in enumerate(reply_blocks):
        chunk_index = chunk_offset + index
        if index:
            # Slack allows roughly one message per second per channel. Keep the bounded reply fan-out
            # in this worker, but do not send it as one burst that consumes a retry per section.
            time.sleep(_SCOUT_SLACK_REPLY_PACE_SECONDS)
        try:
            _remember(
                chunk_index,
                _send_shortening_markdown(partial(_post_reply, chunk_index), blocks, delivery_id=delivery_id),
            )
        except Exception as exc:
            error_code = slack_api_error_code(exc) if isinstance(exc, SlackApiError) else None
            logger.warning(
                "scout_slack_report_thread_reply_failed",
                channel=channel_id,
                delivery_id=delivery_id,
                chunk_index=chunk_index,
                error_code=error_code,
                exc_info=True,
            )
            if error_code in _PERMANENT_SLACK_ERROR_CODES:
                continue
            _record()
            schedule_retry(
                _slack_retry_after_seconds(exc) or 60,
                reply_blocks[index:],
                chunk_index,
                thread_ts,
                fallback,
            )
            return

    end = chunk_offset + len(reply_blocks)
    _delete_scout_report_replies(client, conversation=update_channel, reply_ts=known_ts[end:])
    del known_ts[end:]
    _record()


def _delete_scout_report_replies(client: object, *, conversation: str, reply_ts: list[str]) -> None:
    """Delete threaded replies that the current report no longer has. Best-effort per reply."""
    for ts in reply_ts:
        if not ts:
            continue
        try:
            client.chat_delete(channel=conversation, ts=ts)  # type: ignore[attr-defined]
        except Exception:
            logger.warning("scout_slack_report_thread_reply_delete_failed", channel=conversation, exc_info=True)


def _post_scout_report_lead_message(
    client: WebClient,
    *,
    channel_id: str,
    delivery_id: str,
    blocks: list[dict],
    fallback: str,
    update_ts: str | None = None,
) -> SlackResponse:
    """Post the report's channel message, and post it again without the charts if Slack refuses them.

    With `update_ts`, update that message in `channel_id` instead of posting a new one.

    A chart Slack cannot fetch takes the whole message down, so on any deployment Slack cannot reach
    a chart-bearing report would never arrive. The prose and the report link are the message; the
    charts are the extra, and the report still draws every one of them in the inbox. A message Slack
    finds too long is posted again with a shorter summary for the same reason."""

    def _post(message_blocks: list[dict]) -> SlackResponse:
        if update_ts is not None:
            return client.chat_update(channel=channel_id, ts=update_ts, blocks=message_blocks, text=fallback)
        return client.chat_postMessage(
            channel=channel_id,
            blocks=message_blocks,
            text=fallback,
            client_msg_id=delivery_id,
            unfurl_links=False,
            unfurl_media=False,
        )

    def _post_without_rejected_charts(message_blocks: list[dict]) -> SlackResponse:
        try:
            return _post(message_blocks)
        except SlackApiError as exc:
            error_code = slack_api_error_code(exc)
            if error_code not in _BLOCK_REJECTION_ERROR_CODES or not has_chart_blocks(message_blocks):
                raise
            logger.warning(
                "signals_scout.slack_report_charts_rejected",
                channel=channel_id,
                delivery_id=delivery_id,
                error_code=error_code,
            )
            return _post(strip_chart_blocks(message_blocks))

    return _send_shortening_markdown(_post_without_rejected_charts, blocks, delivery_id=delivery_id)


def post_scout_report_to_slack(
    report: SignalReport,
    run: SignalScoutRun,
    *,
    delivery_id: str,
    integration_id: int,
    channel: str,
    schedule_thread_reply_retry: ScoutSlackReplyRetryScheduler,
    edit_note: str | None = None,
    thread_reports: bool = False,
) -> None:
    if report.team_id != run.team_id:
        raise ScoutSlackPermanentDeliveryError(
            "The scout run does not own the configured report",
            error_code="output_team_mismatch",
        )

    integration = _slack_integration_for_project(
        integration_id=integration_id,
        project_id=report.team.project_id,
    )
    channel_id = _slack_channel_id(channel)

    # Threading applies to a full report only: a note edit is short and posts as a single update.
    threaded = thread_reports and edit_note is None

    # Shared across the initial build and any rebuild so both draw from one render allowance, rather
    # than the rebuild getting a fresh one (which would let one delivery spend two budgets).
    render_budget = new_chart_render_budget()

    def _build_report_message() -> ScoutReportThreadMessages:
        # A note-only edit renders the passed-in note; every other delivery renders live report content.
        if edit_note is not None:
            note_blocks, note_fallback = build_scout_report_note_slack_message(report, run, edit_note)
            return ScoutReportThreadMessages(lead_blocks=note_blocks, fallback=note_fallback, reply_blocks=[])
        if threaded:
            return build_scout_report_thread_slack_messages(
                report, run, delivery_id=delivery_id, render_budget=render_budget
            )
        report_blocks, report_fallback = build_scout_report_slack_message(
            report, run, delivery_id=delivery_id, render_budget=render_budget
        )
        return ScoutReportThreadMessages(lead_blocks=report_blocks, fallback=report_fallback, reply_blocks=[])

    # Building the message renders the report's charts, which can hold the worker for the render
    # budget. Re-read the report after every build and before posting, since an edit in that window
    # can unsurface it (must not post at all) or change its content (the built blocks no longer match
    # the report). On a content change, rebuild from the current report and re-check again — not
    # every edit path enqueues a replacement delivery (the inbox PATCH,
    # `SignalReportViewSet.partial_update`, doesn't), so dropping the message would lose it. The
    # loop is bounded to one rebuild: a further edit racing the rebuild is ordinary last-writer
    # timing, and unchanged charts are reused from the render cache, so a rebuild only re-renders
    # charts the edit actually changed. A note-only message renders the passed-in note, not live
    # content, so it has no revision to guard and never rebuilds.
    messages = ScoutReportThreadMessages(lead_blocks=[], fallback="", reply_blocks=[])
    for _ in range(2):
        content_revision = None if edit_note is not None else report.updated_at
        messages = _build_report_message()
        try:
            report.refresh_from_db()
        except SignalReport.DoesNotExist:
            logger.info("signals_scout.slack_delivery_report_deleted_after_render", report_id=str(report.id))
            return
        if report.status not in DELIVERABLE_REPORT_STATUSES:
            logger.info(
                "signals_scout.slack_delivery_report_not_surfaced_after_render",
                report_id=str(report.id),
                report_status=report.status,
            )
            return
        if content_revision is None or report.updated_at == content_revision:
            break
        logger.info("signals_scout.slack_delivery_report_rebuilt_after_content_change", report_id=str(report.id))

    # An edit path that enqueued a replacement delivery marked it as the report's latest, so yield to
    # it and let that one post. Checked for every full delivery, not only one that rebuilt: an edit
    # landing before this delivery starts leaves nothing to rebuild, so the content is already
    # current and a rebuild-only check would post it here and again under the replacement. A
    # note-only delivery carries its own note rather than report content, and is never marked as a
    # latest delivery, so it has no claim to yield and must always post.
    if edit_note is None and _newer_report_delivery_queued(str(report.id), delivery_id, integration_id, channel):
        logger.info(
            "signals_scout.slack_delivery_yielded_to_newer_delivery",
            report_id=str(report.id),
            delivery_id=delivery_id,
        )
        return

    if not assignment_side_effects_allowed(team_id=report.team_id, report_id=str(report.id)):
        return

    # The build can hold the worker for the whole render budget, long enough for the workspace to be
    # reconnected, which writes a new token to the same row and revokes the one loaded above. Posting
    # with the stale token fails as permanent, so resolve the row again before the post.
    integration = _slack_integration_for_project(
        integration_id=integration_id,
        project_id=report.team.project_id,
    )
    slack = SlackIntegration(integration, source="signals_scout")
    client = slack.client
    # A full delivery of a report already in this destination updates that message in place, so an
    # edit does not post the whole report again. A note-only edit is new content and always posts.
    existing = (
        scout_report_slack_message(
            team_id=report.team_id,
            report_id=str(report.id),
            slack_workspace_id=integration.integration_id or "",
            target=channel_id,
        )
        if edit_note is None
        else None
    )
    try:
        _ensure_dm_recipient_eligible(slack, channel_id)
        response = None
        invite: list[dict] = []
        if existing is not None:
            invite = _report_lead_invite_footer(
                integration, scout_team_id=run.team_id, channel_id=channel_id, existing=existing, edit_note=edit_note
            )
            try:
                response = _post_scout_report_lead_message(
                    client,
                    channel_id=existing.channel,
                    delivery_id=delivery_id,
                    blocks=[*messages.lead_blocks, *invite],
                    fallback=messages.fallback,
                    update_ts=existing.thread_ts,
                )
            except SlackApiError as exc:
                if slack_api_error_code(exc) not in _STALE_MESSAGE_ERROR_CODES:
                    raise
                logger.info(
                    "signals_scout.slack_report_update_target_gone",
                    report_id=str(report.id),
                    error_code=slack_api_error_code(exc),
                )
                existing = None
        if response is None:
            invite = _report_lead_invite_footer(
                integration, scout_team_id=run.team_id, channel_id=channel_id, existing=None, edit_note=edit_note
            )
            response = _post_scout_report_lead_message(
                client,
                channel_id=channel_id,
                delivery_id=delivery_id,
                blocks=[*messages.lead_blocks, *invite],
                fallback=messages.fallback,
            )
    except SlackApiError as exc:
        error_code = slack_api_error_code(exc)
        if error_code in _PERMANENT_SLACK_ERROR_CODES:
            raise ScoutSlackPermanentDeliveryError(
                f"Slack rejected the scout report with {error_code}",
                error_code=error_code,
            ) from exc
        raise

    logger.info(
        "signals_scout.slack_report_delivered",
        report_id=str(report.id),
        delivery_id=delivery_id,
        updated_in_place=existing is not None,
    )

    if existing is not None:
        thread_ts: object = existing.thread_ts
        # The conversation Slack posted into, which for a member target is the direct message it
        # opened rather than the id we sent. An inbound mention names the conversation.
        conversation = existing.channel
        reply_ts = existing.reply_ts
    else:
        if invite:
            _mark_scout_invite_posted(integration.id, channel_id)
        thread_ts = response.get("ts")
        conversation = str(response.get("channel") or channel_id)
        reply_ts = []
        if thread_ts:
            record_report_slack_thread(
                slack_workspace_id=integration.integration_id or "",
                team_id=report.team_id,
                report_id=str(report.id),
                integration_id=integration.id,
                channel=conversation,
                thread_ts=str(thread_ts),
                kind=(
                    SignalReportSlackThread.Kind.SCOUT_REPORT
                    if edit_note is None
                    else SignalReportSlackThread.Kind.SCOUT_REPORT_NOTE
                ),
                target=channel_id if edit_note is None else None,
                has_reply_invite=bool(invite),
            )

    def _record_reply_ts(posted: list[str]) -> None:
        record_scout_report_slack_replies(
            team_id=report.team_id,
            slack_workspace_id=integration.integration_id or "",
            channel=conversation,
            thread_ts=str(thread_ts),
            reply_ts=posted,
        )

    if threaded:
        _post_scout_report_thread_replies(
            client,
            channel_id=channel_id,
            thread_ts=thread_ts,
            delivery_id=delivery_id,
            reply_blocks=messages.reply_blocks,
            fallback=messages.fallback,
            schedule_retry=schedule_thread_reply_retry,
            conversation=conversation,
            reply_ts=reply_ts,
            record_reply_ts=_record_reply_ts,
        )
    elif reply_ts:
        # The report was threaded before and is not now, so its lead carries the whole summary.
        _delete_scout_report_replies(client, conversation=conversation, reply_ts=reply_ts)
        _record_reply_ts([])


def _scout_url(team_id: int, skill_name: str) -> str:
    return f"{settings.SITE_URL.rstrip('/')}/project/{team_id}/inbox/scouts/{quote(skill_name, safe='')}"


def build_scout_message_slack_message(message: SignalScoutMessage) -> tuple[list[dict], str]:
    """Render one scout message: the scout, the title, the body, then links to its report and scout."""
    scout_name = _scout_name(message.run)
    title = " ".join(message.title.split())[:150] or "Scout message"
    blocks: list[dict] = [
        _scout_post_context_block("Message", scout_name, message.route_key),
        {"type": "header", "text": {"type": "plain_text", "text": title}},
    ]
    rendered_body = prepare_slack_markdown(bare_misleading_link_labels(message.body.strip()))
    if rendered_body:
        blocks.append(slack_markdown_block(rendered_body))
    buttons: list[dict] = []
    if message.report_id is not None:
        buttons.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "View report"},
                "url": build_report_url(message.team_id, message.report_id, ReportLinkSource.SLACK_SCOUT),
            }
        )
    buttons.append(
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "View scout"},
            "url": _scout_url(message.team_id, message.skill_name),
        }
    )
    blocks.append({"type": "actions", "elements": buttons})
    fallback = f"Scout · {escape_slack_mrkdwn(scout_name)}: {escape_slack_mrkdwn(title[:200])}"
    return blocks, fallback


def _view_report_button(message: SignalScoutMessage, report_id: uuid.UUID) -> dict:
    return {
        "type": "button",
        "text": {"type": "plain_text", "text": "View report"},
        "url": build_report_url(message.team_id, report_id, ReportLinkSource.SLACK_SCOUT),
    }


def build_combined_scout_message_slack_message(messages: list[SignalScoutMessage]) -> tuple[list[dict], str]:
    """Render several messages of one run as one post: the scout and the count once, then each message's
    title and body in queue order, then the links.

    Each message keeps its own report link when they point at different reports. When they share one,
    the post ends with a single report link instead."""
    first = messages[0]
    scout_name = escape_slack_mrkdwn(_scout_name(first.run))
    report_ids = {message.report_id for message in messages}
    shared_report_id = next(iter(report_ids)) if len(report_ids) == 1 else None
    blocks: list[dict] = [_scout_post_context_block(f"{len(messages)} messages", _scout_name(first.run))]
    for index, message in enumerate(messages):
        if index:
            blocks.append({"type": "divider"})
        title = " ".join(message.title.split())[:150] or "Scout message"
        # A rich text element is plain text with a style, so a title is never read as markup.
        blocks.append(
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [{"type": "text", "text": title, "style": {"bold": True}}],
                    }
                ],
            }
        )
        rendered_body = prepare_slack_markdown(bare_misleading_link_labels(message.body.strip()))
        if rendered_body:
            blocks.append(slack_markdown_block(rendered_body))
        if shared_report_id is None and message.report_id is not None:
            blocks.append({"type": "actions", "elements": [_view_report_button(message, message.report_id)]})
    buttons: list[dict] = []
    if shared_report_id is not None:
        buttons.append(_view_report_button(first, shared_report_id))
    buttons.append(
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "View scout"},
            "url": _scout_url(first.team_id, first.skill_name),
        }
    )
    blocks.append({"type": "actions", "elements": buttons})
    fallback = f"Scout · {scout_name}: {len(messages)} messages"
    return blocks, fallback


def _ensure_channel_not_shared(client: WebClient, channel_id: str) -> None:
    """Refuse a channel shared with another workspace. Checked at send time, because a channel can
    be connected to another workspace after the route was saved."""
    channel = client.conversations_info(channel=channel_id)["channel"]
    if is_shared_channel(channel):
        raise ScoutSlackPermanentDeliveryError(
            "Scout messages are never posted to a channel shared with another workspace",
            error_code="shared_channel",
        )


def _ensure_message_delivery_authorized(delivery: SignalScoutMessageDelivery, *, integration_id: int) -> None:
    """Refuse a delivery its route no longer allows. Checked before every post and retry, because an owner
    can remove a recipient, a route or the integration, or turn `emit` or the flag off, while it waits in the queue."""
    message = delivery.message
    config = message.run.scout_config
    destinations = config.output_destinations if config is not None else None
    refusal: str | None = None
    if not scout_send_message_enabled(message.run.team):
        refusal = "flag_off"
    elif config is not None and not config.emit:
        refusal = "emit_off"
    elif (route := find_message_route(destinations, message.route_key)) is None:
        refusal = "route_removed"
    elif not any(
        target.target_id == delivery.target_id and target.type == delivery.target_type for target in route.targets
    ):
        refusal = "recipient_removed"
    elif (
        not isinstance(destinations, dict)
        or not isinstance(destinations.get("slack"), dict)
        or destinations["slack"].get("integration_id") != integration_id
    ):
        refusal = "integration_changed"
    elif message.report is None or message.report.status in UNSENDABLE_REPORT_STATUSES:
        refusal = "report_hidden"
    if refusal is not None:
        raise ScoutSlackPermanentDeliveryError(
            f"The scout message route no longer allows this delivery ({refusal})", error_code=refusal
        )


def post_scout_message_to_slack(
    delivery: SignalScoutMessageDelivery,
    *,
    delivery_id: str,
    integration_id: int,
    channel: str,
) -> None:
    """Post one delivery, or every delivery of its combined post when it has a `post_group`."""
    deliveries = _post_group_deliveries(delivery) if delivery.post_group is not None else [delivery]
    # The task acks late, so a worker lost after the post retries a delivery that already landed.
    deliveries = [entry for entry in deliveries if entry.status != SignalScoutMessageDelivery.Status.SENT]
    if not deliveries:
        return
    deliveries = _authorized_deliveries(deliveries, integration_id=integration_id)
    message = deliveries[0].message
    integration = _slack_integration_for_project(integration_id=integration_id, project_id=message.run.team.project_id)
    channel_id = _slack_channel_id(channel)
    if len(deliveries) > 1:
        blocks, fallback = build_combined_scout_message_slack_message([entry.message for entry in deliveries])
    else:
        blocks, fallback = build_scout_message_slack_message(message)
    slack = SlackIntegration(integration, source="signals_scout")
    client = slack.client
    try:
        if delivery.target_type == SignalScoutMessageDelivery.TargetType.SLACK_DM:
            _ensure_dm_recipient_eligible(slack, channel_id)
        else:
            _ensure_channel_not_shared(client, channel_id)
        response = _send_shortening_markdown(
            lambda message_blocks: client.chat_postMessage(
                channel=channel_id,
                blocks=message_blocks,
                text=fallback,
                client_msg_id=delivery_id,
                unfurl_links=False,
                unfurl_media=False,
            ),
            blocks,
            delivery_id=delivery_id,
        )
    except SlackApiError as exc:
        error_code = slack_api_error_code(exc)
        if error_code in _PERMANENT_SLACK_ERROR_CODES:
            raise ScoutSlackPermanentDeliveryError(
                f"Slack rejected the scout message with {error_code}",
                error_code=error_code,
            ) from exc
        raise
    SignalScoutMessageDelivery.all_teams.filter(
        team_id=message.team_id, pk__in=[entry.pk for entry in deliveries]
    ).update(
        status=SignalScoutMessageDelivery.Status.SENT,
        slack_ts=str(response.get("ts") or "") or None,
        error_code=None,
        updated_at=timezone.now(),
    )


def _post_group_deliveries(delivery: SignalScoutMessageDelivery) -> list[SignalScoutMessageDelivery]:
    return list(
        SignalScoutMessageDelivery.all_teams.select_related(
            "message__run__team", "message__run__scout_config", "message__report"
        )
        .filter(team_id=delivery.team_id, message__run_id=delivery.message.run_id, post_group=delivery.post_group)
        .order_by("message__created_at", "message_id")
    )


def _authorized_deliveries(
    deliveries: list[SignalScoutMessageDelivery], *, integration_id: int
) -> list[SignalScoutMessageDelivery]:
    """The deliveries their routes still allow. In a combined post, a refused delivery fails on its own
    and the rest still go out; the post is refused only when none is left."""
    if len(deliveries) == 1:
        _ensure_message_delivery_authorized(deliveries[0], integration_id=integration_id)
        return deliveries
    authorized: list[SignalScoutMessageDelivery] = []
    refusal: ScoutSlackPermanentDeliveryError | None = None
    for entry in deliveries:
        try:
            _ensure_message_delivery_authorized(entry, integration_id=integration_id)
        except ScoutSlackPermanentDeliveryError as exc:
            refusal = exc
            _mark_failed(SignalScoutMessageDelivery.all_teams.filter(pk=entry.pk), error_code=exc.error_code)
            continue
        authorized.append(entry)
    if not authorized and refusal is not None:
        raise refusal
    return authorized


def _mark_failed(deliveries: QuerySet[SignalScoutMessageDelivery], *, error_code: str | None) -> None:
    deliveries.exclude(status=SignalScoutMessageDelivery.Status.SENT).update(
        status=SignalScoutMessageDelivery.Status.FAILED,
        error_code=(error_code or "unknown")[:64],
        updated_at=timezone.now(),
    )


def mark_scout_message_delivery_failed(*, team_id: int, delivery_id: str, error_code: str | None) -> None:
    """Fail a delivery, and every other delivery of its combined post, since they share the one post."""
    deliveries = SignalScoutMessageDelivery.all_teams.filter(team_id=team_id, id=delivery_id)
    post_group = deliveries.values_list("post_group", flat=True).first()
    if post_group is not None:
        deliveries = SignalScoutMessageDelivery.all_teams.filter(team_id=team_id, post_group=post_group)
    _mark_failed(deliveries, error_code=error_code)
