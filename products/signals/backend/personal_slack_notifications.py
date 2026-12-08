"""Living Slack bot DM cards for self-driving inbox reports.

When a user enables "Notify me directly -> Direct message" in inbox settings and passes the
`signals-personal-slack-notifications` feature flag, their DM renders as a Graphite-style
attachment card with inline report actions. Subsequent report and pull request transitions update
that card in place via `chat.update` rather than posting follow-up replies.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from django.db import transaction

from slack_sdk.errors import SlackApiError

from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models import Team, User
from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.integration import SlackIntegration
from posthog.ph_client import feature_enabled_or_false
from posthog.slack.formatting import escape_slack_mrkdwn as _escape_mrkdwn

from products.signals.backend.assignment_flags import assignment_side_effects_allowed
from products.signals.backend.implementation_pr import ImplementationPr, fetch_implementation_prs_for_reports
from products.signals.backend.models import (
    SignalReport,
    SignalReportPullRequest,
    SignalReportSlackThread,
    SignalUserAutonomyConfig,
)
from products.signals.backend.report_access import may_read_reports
from products.signals.backend.report_urls import ReportLinkSource, build_report_url
from products.signals.backend.scout_authorship import report_is_hidden_from_inbox
from products.signals.backend.slack_formatting import (
    is_safe_slack_http_url,
    prepare_slack_markdown as _prepare_markdown,
    strip_chart_references as _strip_chart_references,
)
from products.signals.backend.slack_inbox_notifications import (
    _INBOX_INVITE_UTM_TAGS,
    _PRIORITY_EMOJI,
    _channel_id_from_target,
    _display_title,
    _impact_excerpt,
    _latest_actionability_judgment,
    _latest_priority,
    _section_body,
    _should_offer_implementation,
    _summary_excerpt,
)
from products.signals.backend.slack_report_threads import record_report_slack_thread
from products.slack_app.backend.facade.api import (
    slack_followup_invite,
    slack_report_implementation_button,
    slack_report_state_buttons,
)

logger = logging.getLogger(__name__)

# pinned: feature flag key — renaming orphans server-side rollout state
PERSONAL_SLACK_NOTIFICATIONS_FLAG = "signals-personal-slack-notifications"

_MAX_CARD_PRS = 3

_STALE_UPDATE_ERROR_CODES = frozenset(
    {
        "message_not_found",
        "cant_update_message",
        "edit_window_closed",
        "channel_not_found",
        "is_archived",
        "account_inactive",
        "token_revoked",
        "invalid_auth",
    }
)

_ACTIVE_PR_STATES = frozenset(
    {
        SignalReportPullRequest.State.OPEN,
        SignalReportPullRequest.State.DRAFT,
        SignalReportPullRequest.State.UNKNOWN,
    }
)

_PR_STATE_LABELS: dict[str, str] = {
    SignalReportPullRequest.State.DRAFT: "Draft",
    SignalReportPullRequest.State.OPEN: "Open",
    SignalReportPullRequest.State.MERGED: "Merged",
    SignalReportPullRequest.State.CLOSED: "Closed",
}

_REVIEW_DECISION_LABELS: dict[str, str] = {
    SignalReportPullRequest.ReviewDecision.APPROVED: "Approved",
    SignalReportPullRequest.ReviewDecision.CHANGES_REQUESTED: "Changes requested",
    SignalReportPullRequest.ReviewDecision.REVIEW_REQUIRED: "Review required",
}


_TRANSIENT_SLACK_ERROR_CODES = frozenset(
    {
        "ratelimited",
        "internal_error",
        "request_timeout",
        "service_unavailable",
    }
)


class PersonalSlackCardSyncRetry(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Personal Slack card sync needs a retry")
        self.retry_after = retry_after


def _transient_retry_after(error: Exception) -> int | None:
    if isinstance(error, SlackApiError):
        status = error.response.status_code
        error_code = error.response.get("error") if error.response else None
        if status != 429 and status < 500 and error_code not in _TRANSIENT_SLACK_ERROR_CODES:
            return None
        wait = str(error.response.headers.get("Retry-After", "0"))
        return int(wait) if wait.isdigit() else 0
    if isinstance(error, TimeoutError | OSError):
        return 0
    return None


@frozen
class _CardUpdateResult:
    updated: bool
    retry_after: int | None = None


@frozen
class PersonalSlackCardStatus:
    key: str
    label: str
    plain_label: str
    accent_color: str
    is_terminal: bool


@frozen
class PersonalSlackCardInput:
    report_id: str
    team_id: int
    title: str | None
    summary: str | None
    report_status: str
    priority: str | None
    pull_requests: tuple[ImplementationPr, ...]
    offer_implementation: bool
    slack_integration_id: int
    followup_invite_block: dict[str, Any] | None = None


@frozen
class PersonalSlackCardPayload:
    text: str
    attachments: list[dict[str, Any]]
    status_key: str


def user_personal_slack_notifications_enabled(user: User, organization_id: UUID | str) -> bool:
    """Evaluate the user-keyed rollout flag. Fails closed on flag service errors."""
    try:
        return feature_enabled_or_false(
            PERSONAL_SLACK_NOTIFICATIONS_FLAG,
            user.distinct_id or f"user_{user.id}",
            groups={"organization": str(organization_id)},
            group_properties={"organization": {"id": str(organization_id)}},
            send_feature_flag_events=False,
            only_evaluate_locally=False,
        )
    except Exception:
        logger.warning(
            "signals_personal_slack_flag_check_failed",
            extra={"user_id": user.id, "organization_id": str(organization_id)},
            exc_info=True,
        )
        return False


def use_personal_slack_card_for_users(users: Sequence[User], organization_id: UUID | str) -> bool:
    return any(user_personal_slack_notifications_enabled(user, organization_id) for user in users)


def _select_primary_pr(pull_requests: Sequence[ImplementationPr]) -> ImplementationPr | None:
    if not pull_requests:
        return None
    for pr in pull_requests:
        if not pr.merged and pr.state in _ACTIVE_PR_STATES:
            return pr
    for pr in pull_requests:
        if pr.merged or pr.state == SignalReportPullRequest.State.MERGED:
            return pr
    return pull_requests[0]


def resolve_personal_card_status(
    report_status: str, pull_requests: Sequence[ImplementationPr]
) -> PersonalSlackCardStatus:
    if report_status == SignalReport.Status.RESOLVED:
        return PersonalSlackCardStatus(
            key="resolved",
            label="✅ Resolved",
            plain_label="Resolved",
            accent_color="#16A34A",
            is_terminal=True,
        )
    if report_status in {SignalReport.Status.SUPPRESSED, SignalReport.Status.DELETED}:
        return PersonalSlackCardStatus(
            key="dismissed",
            label="Dismissed",
            plain_label="Dismissed",
            accent_color="#6B7280",
            is_terminal=True,
        )
    if report_status == SignalReport.Status.CLOSED:
        return PersonalSlackCardStatus(
            key="closed",
            label="Closed",
            plain_label="Closed",
            accent_color="#6B7280",
            is_terminal=True,
        )

    primary_pr = _select_primary_pr(pull_requests)
    if primary_pr is not None:
        all_terminal = all(
            pr.merged or pr.state in {SignalReportPullRequest.State.MERGED, SignalReportPullRequest.State.CLOSED}
            for pr in pull_requests
        )
        if all_terminal:
            if any(pr.merged or pr.state == SignalReportPullRequest.State.MERGED for pr in pull_requests):
                return PersonalSlackCardStatus(
                    key="pr_merged",
                    label="🟣 PR merged",
                    plain_label="PR merged",
                    accent_color="#7C3AED",
                    is_terminal=True,
                )
            return PersonalSlackCardStatus(
                key="pr_closed",
                label="PR closed",
                plain_label="PR closed",
                accent_color="#6B7280",
                is_terminal=True,
            )

        if primary_pr.review_decision == SignalReportPullRequest.ReviewDecision.CHANGES_REQUESTED:
            return PersonalSlackCardStatus(
                key="changes_requested",
                label="🔁 Changes requested",
                plain_label="Changes requested",
                accent_color="#DC2626",
                is_terminal=False,
            )
        if primary_pr.review_decision == SignalReportPullRequest.ReviewDecision.APPROVED:
            return PersonalSlackCardStatus(
                key="pr_approved",
                label="✅ PR approved",
                plain_label="PR approved",
                accent_color="#16A34A",
                is_terminal=False,
            )
        if primary_pr.state == SignalReportPullRequest.State.DRAFT:
            return PersonalSlackCardStatus(
                key="draft_pr",
                label="📝 Draft PR opened",
                plain_label="Draft PR opened",
                accent_color="#2563EB",
                is_terminal=False,
            )
        return PersonalSlackCardStatus(
            key="pr_ready",
            label="👀 PR ready for review",
            plain_label="PR ready for review",
            accent_color="#D97706",
            is_terminal=False,
        )

    return PersonalSlackCardStatus(
        key="needs_review",
        label="Needs review",
        plain_label="Needs review",
        accent_color="#2563EB",
        is_terminal=False,
    )


def _format_pr_chip(pr: ImplementationPr) -> str | None:
    if not is_safe_slack_http_url(pr.url):
        return None
    parsed = GitHubIntegrationBase.parse_pull_request_url(pr.url)
    label = f"{parsed.repository}#{parsed.number}" if parsed is not None else "Pull request"
    escaped_label = _escape_mrkdwn(label).replace("|", "-")
    state_note = (
        _REVIEW_DECISION_LABELS.get(pr.review_decision or "")
        if not pr.merged and pr.state == SignalReportPullRequest.State.OPEN and pr.review_decision
        else None
    ) or ("Merged" if pr.merged or pr.state == SignalReportPullRequest.State.MERGED else _PR_STATE_LABELS.get(pr.state))
    suffix = f" ({state_note})" if state_note else ""
    return f"<{pr.url}|{escaped_label}>{suffix}"


def _build_personal_card_actions(
    card: PersonalSlackCardInput,
    *,
    is_terminal: bool,
    primary_pr: ImplementationPr | None,
    report_url: str,
) -> list[dict[str, Any]]:
    has_safe_pr = primary_pr is not None and is_safe_slack_http_url(primary_pr.url)
    if is_terminal:
        elements: list[dict[str, Any]] = []
        if has_safe_pr and primary_pr is not None:
            elements.append(
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "View PR", "emoji": True},
                    "url": primary_pr.url,
                }
            )
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Open in PostHog", "emoji": True},
                "url": report_url,
            }
        )
        return elements

    elements = []
    if has_safe_pr and primary_pr is not None:
        elements.append(
            {
                "type": "button",
                "style": "primary",
                "text": {"type": "plain_text", "text": "Review PR", "emoji": True},
                "url": primary_pr.url,
            }
        )
    elif card.offer_implementation:
        elements.append(slack_report_implementation_button(card.slack_integration_id))
    elements.append(
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Review in PostHog", "emoji": True},
            "url": report_url,
        }
    )
    elements.extend(
        slack_report_state_buttons(
            integration_id=card.slack_integration_id,
            report_id=card.report_id,
            team_id=card.team_id,
            offer_remove_reviewer=True,
        )
    )
    return elements


def build_personal_slack_card(card: PersonalSlackCardInput) -> PersonalSlackCardPayload:
    status = resolve_personal_card_status(card.report_status, card.pull_requests)
    title = _display_title(card.title)
    report_url = build_report_url(card.team_id, card.report_id, ReportLinkSource.SLACK)
    escaped_title = _escape_mrkdwn(title).replace("|", "-")

    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{status.label}* · <{report_url}|{escaped_title}>", "verbatim": True},
        }
    ]

    if not status.is_terminal:
        summary = _strip_chart_references(card.summary or "")
        body_parts: list[str] = []
        if summary_text := _summary_excerpt(summary):
            body_parts.append(summary_text)
        if impact_text := _impact_excerpt(summary):
            body_parts.append(f"**Impact:** {impact_text}")
        if body_parts:
            body = _prepare_markdown("\n\n".join(body_parts))
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": _section_body(body), "verbatim": True},
                }
            )

    context_parts: list[str] = []
    if priority_emoji := _PRIORITY_EMOJI.get(card.priority or ""):
        context_parts.append(f"{priority_emoji} *{card.priority}*")
    pr_chips = [chip for pr in card.pull_requests[:_MAX_CARD_PRS] if (chip := _format_pr_chip(pr)) is not None]
    if pr_chips:
        context_parts.append(" · ".join(pr_chips))
    if context_parts:
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": " · ".join(context_parts), "verbatim": True}],
            }
        )

    action_elements = _build_personal_card_actions(
        card,
        is_terminal=status.is_terminal,
        primary_pr=_select_primary_pr(card.pull_requests),
        report_url=report_url,
    )
    blocks.append({"type": "actions", "elements": action_elements})

    if not status.is_terminal and card.followup_invite_block is not None:
        blocks.append(card.followup_invite_block)

    fallback = f"{status.plain_label}: {_escape_mrkdwn(title)}"
    return PersonalSlackCardPayload(
        text=fallback,
        attachments=[{"color": status.accent_color, "blocks": blocks}],
        status_key=status.key,
    )


def _slack_client_for(integration: IntegrationRecord, cache_map: dict[int, SlackIntegration]) -> SlackIntegration:
    if integration.id not in cache_map:
        cache_map[integration.id] = SlackIntegration(integration, source="signals_inbox", timeout_seconds=10)
    return cache_map[integration.id]


def _existing_personal_dm_thread(
    *, team_id: int, report_id: str, slack_workspace_id: str, slack_user_id: str
) -> SignalReportSlackThread | None:
    return (
        SignalReportSlackThread.objects.for_team(team_id)
        .filter(
            report_id=report_id,
            slack_workspace_id=slack_workspace_id,
            kind=SignalReportSlackThread.Kind.PERSONAL_DM,
            target=slack_user_id,
        )
        .order_by("-created_at")
        .first()
    )


def _build_card_for_report(
    report: SignalReport,
    *,
    integration: IntegrationRecord,
    priority: str | None,
    pull_requests: Sequence[ImplementationPr],
    offer_implementation: bool,
) -> PersonalSlackCardPayload:
    ai_enabled = bool(report.team.organization.is_ai_data_processing_approved)
    invite = slack_followup_invite(integration, utm_tags=_INBOX_INVITE_UTM_TAGS, ai_enabled=ai_enabled)
    return build_personal_slack_card(
        PersonalSlackCardInput(
            report_id=str(report.id),
            team_id=report.team_id,
            title=report.title,
            summary=report.summary,
            report_status=report.status,
            priority=priority,
            pull_requests=tuple(pull_requests),
            offer_implementation=offer_implementation,
            slack_integration_id=integration.id,
            followup_invite_block=invite,
        )
    )


def deliver_personal_slack_card(
    *,
    report: SignalReport,
    integration: IntegrationRecord,
    slack: SlackIntegration,
    slack_user_id: str,
    recipient_user_ids: list[int],
    priority: str | None,
    offer_implementation: bool,
) -> bool:
    """Post a personal DM card, or update an existing one in place on repeat delivery."""
    report_id = str(report.id)
    team_id = report.team_id
    workspace_id = integration.integration_id or ""
    pull_requests = fetch_implementation_prs_for_reports([report_id], team_id=team_id, using="default").get(
        report_id, []
    )
    payload = _build_card_for_report(
        report,
        integration=integration,
        priority=priority,
        pull_requests=pull_requests,
        offer_implementation=offer_implementation,
    )
    existing = (
        _existing_personal_dm_thread(
            team_id=team_id,
            report_id=report_id,
            slack_workspace_id=workspace_id,
            slack_user_id=slack_user_id,
        )
        if workspace_id
        else None
    )
    if existing is not None:
        slack.client.chat_update(
            channel=existing.channel,
            ts=existing.thread_ts,
            text=payload.text,
            blocks=[],
            attachments=payload.attachments,
        )
        return True

    response = slack.client.chat_postMessage(
        channel=slack_user_id,
        text=payload.text,
        attachments=payload.attachments,
        unfurl_links=False,
        unfurl_media=False,
    )
    thread_ts = response.get("ts") if hasattr(response, "get") else None
    posted_channel = response.get("channel") if hasattr(response, "get") else None
    if thread_ts and workspace_id:
        record_report_slack_thread(
            slack_workspace_id=workspace_id,
            team_id=team_id,
            report_id=report_id,
            integration_id=integration.id,
            channel=str(posted_channel or slack_user_id),
            thread_ts=str(thread_ts),
            kind=SignalReportSlackThread.Kind.PERSONAL_DM,
            target=slack_user_id,
            recipient_user_ids=recipient_user_ids,
        )
    return True


def retire_personal_slack_cards_for_user(*, team_id: int, report_id: str, user_id: int) -> None:
    """Stop refreshing personal DM cards for a reviewer who clicked Remove me."""
    threads = SignalReportSlackThread.objects.for_team(team_id).filter(
        report_id=report_id,
        kind=SignalReportSlackThread.Kind.PERSONAL_DM,
        recipient_user_ids__contains=[user_id],
    )
    for thread in threads:
        remaining = [uid for uid in (thread.recipient_user_ids or []) if uid != user_id]
        if not remaining:
            thread.delete()
        else:
            thread.recipient_user_ids = remaining
            thread.save(update_fields=["recipient_user_ids"])


def _recipient_still_opted_in(user: User, thread: SignalReportSlackThread, team: Team) -> bool:
    if not user_personal_slack_notifications_enabled(user, team.organization_id):
        return False
    config = (
        SignalUserAutonomyConfig.objects.filter(user_id=user.id)
        .values("slack_notification_integration_id", "slack_notification_channel")
        .first()
    )
    if config is None or not config["slack_notification_channel"]:
        return False
    if thread.integration_id is not None and config["slack_notification_integration_id"] != thread.integration_id:
        return False
    target_id = _channel_id_from_target(config["slack_notification_channel"])
    return bool(thread.target) and target_id == thread.target


def _thread_recipient_has_access(slack: SlackIntegration, thread: SignalReportSlackThread, team: Team) -> bool:
    if thread.target and slack.get_user_by_id(thread.target) is None:
        return False
    recipient_ids = thread.recipient_user_ids or []
    if not recipient_ids:
        return False
    user_uuids = [
        str(uuid) for uuid in User.objects.filter(id__in=recipient_ids, is_active=True).values_list("uuid", flat=True)
    ]
    if not user_uuids:
        return False
    return any(
        may_read_reports(user=user, team=team) and _recipient_still_opted_in(user, thread, team)
        for user in team.all_users_with_access(user_uuids=user_uuids)
    )


def _project_slack_integrations(team: Team, integration_ids: set[int]) -> dict[int, IntegrationRecord]:
    integrations: dict[int, IntegrationRecord] = {}
    for environment_id in Team.objects.filter(project_id=team.project_id).values_list("id", flat=True):
        integrations.update(IntegrationManager.slack.oauth.get_many(environment_id, integration_ids))
    return integrations


def _update_personal_dm_thread(
    report: SignalReport,
    thread: SignalReportSlackThread,
    integration: IntegrationRecord,
    slack: SlackIntegration,
    *,
    priority: str | None,
    pull_requests: Sequence[ImplementationPr],
    offer_implementation: bool,
) -> _CardUpdateResult:
    try:
        if not _thread_recipient_has_access(slack, thread, report.team):
            return _CardUpdateResult(updated=False)
        payload = _build_card_for_report(
            report,
            integration=integration,
            priority=priority,
            pull_requests=pull_requests,
            offer_implementation=offer_implementation,
        )
        slack.client.chat_update(
            channel=thread.channel,
            ts=thread.thread_ts,
            text=payload.text,
            blocks=[],
            attachments=payload.attachments,
        )
        return _CardUpdateResult(updated=True)
    except SlackApiError as exc:
        error_code = exc.response.get("error") if exc.response else None
        if error_code in _STALE_UPDATE_ERROR_CODES:
            logger.info(
                "signals_personal_slack_card_update_skipped_stale",
                extra={
                    "report_id": str(report.id),
                    "team_id": report.team_id,
                    "thread_id": str(thread.id),
                    "error": error_code,
                },
            )
            return _CardUpdateResult(updated=False)
        logger.warning(
            "signals_personal_slack_card_update_failed",
            extra={
                "report_id": str(report.id),
                "team_id": report.team_id,
                "thread_id": str(thread.id),
                "error": error_code,
            },
            exc_info=True,
        )
        return _CardUpdateResult(updated=False, retry_after=_transient_retry_after(exc))
    except Exception as exc:
        logger.warning(
            "signals_personal_slack_card_update_failed",
            extra={"report_id": str(report.id), "team_id": report.team_id, "thread_id": str(thread.id)},
            exc_info=True,
        )
        return _CardUpdateResult(updated=False, retry_after=_transient_retry_after(exc))


def sync_personal_slack_report_cards(*, team_id: int, report_id: str, raise_on_transient: bool = False) -> int:
    """Update existing personal Slack bot DM cards for a report in place. Never posts new messages."""
    if not assignment_side_effects_allowed(team_id=team_id, report_id=report_id):
        return 0
    threads = list(
        SignalReportSlackThread.objects.for_team(team_id)
        .filter(
            report_id=report_id,
            kind=SignalReportSlackThread.Kind.PERSONAL_DM,
            integration_id__isnull=False,
        )
        .order_by("created_at")
    )
    if not threads:
        return 0

    report = SignalReport.objects.select_related("team__organization").filter(id=report_id, team_id=team_id).first()
    if (
        report is None
        or not report.team.organization.is_active
        or report.status == SignalReport.Status.DELETED
        or report_is_hidden_from_inbox(team_id, report_id)
    ):
        return 0

    integration_ids = {thread.integration_id for thread in threads if thread.integration_id is not None}
    integrations = _project_slack_integrations(report.team, integration_ids)
    if not integrations:
        return 0

    priority = _latest_priority(report)
    actionability = _latest_actionability_judgment(report)
    pull_requests = fetch_implementation_prs_for_reports([report_id], team_id=team_id, using="default").get(
        report_id, []
    )
    offer_implementation = _should_offer_implementation(report, actionability)
    slack_clients: dict[int, SlackIntegration] = {}
    updated = 0
    retry_after: int | None = None

    for thread in threads:
        integration = integrations.get(thread.integration_id) if thread.integration_id is not None else None
        if integration is None or integration.integration_id != thread.slack_workspace_id:
            continue
        slack = _slack_client_for(integration, slack_clients)
        result = _update_personal_dm_thread(
            report,
            thread,
            integration,
            slack,
            priority=priority,
            pull_requests=pull_requests,
            offer_implementation=offer_implementation,
        )
        if result.updated:
            updated += 1
        elif result.retry_after is not None:
            retry_after = max(retry_after or 0, result.retry_after)

    if retry_after is not None and raise_on_transient:
        raise PersonalSlackCardSyncRetry(retry_after)
    return updated


def schedule_personal_slack_report_card_sync(*, team_id: int, report_id: str) -> None:
    """Queue an in-place card sync after commit when the report has any personal DM card."""
    if not (
        SignalReportSlackThread.objects.for_team(team_id)
        .filter(report_id=report_id, kind=SignalReportSlackThread.Kind.PERSONAL_DM)
        .exists()
    ):
        return

    from products.signals.backend.tasks import sync_personal_slack_report_cards_task  # noqa: PLC0415

    transaction.on_commit(
        lambda: sync_personal_slack_report_cards_task.delay(team_id=team_id, report_id=report_id),
        robust=True,
    )
