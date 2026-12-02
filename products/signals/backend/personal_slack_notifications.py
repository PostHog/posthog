"""Independent personal Slack bot DM notifications for self-driving inbox reports.

Sends one living DM card per report to each suggested reviewer who enabled the setting, passes
the `signals-personal-slack-notifications` feature flag, and maps to an eligible Slack member in
a workspace connected to the project. Subsequent report and pull request transitions update that
card in place via `chat.update` rather than posting follow-up replies.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from typing import Any
from uuid import UUID

from django.db import transaction

from rest_framework import serializers
from slack_sdk.errors import SlackApiError

from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models import Team, User
from posthog.models.github_integration_base import GitHubIntegrationBase
from posthog.models.integration import SlackIntegration
from posthog.models.user_integration import UserIntegration
from posthog.ph_client import feature_enabled_or_false, ph_scoped_capture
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
    _ACTIONABLE_VALUES,
    _INBOX_INVITE_UTM_TAGS,
    _PRIORITY_EMOJI,
    _display_title,
    _impact_excerpt,
    _latest_actionability_judgment,
    _latest_priority,
    _section_body,
    _should_offer_implementation,
    _summary_excerpt,
    resolve_suggested_reviewer_user_ids,
)
from products.signals.backend.slack_notification_targets import lookup_slack_user_id_by_email
from products.signals.backend.slack_report_threads import record_report_slack_thread
from products.slack_app.backend.facade.api import (
    slack_followup_invite,
    slack_report_implementation_button,
    slack_report_state_buttons,
)

logger = logging.getLogger(__name__)

# pinned: feature flag key — renaming orphans server-side rollout state
PERSONAL_SLACK_NOTIFICATIONS_FLAG = "signals-personal-slack-notifications"

_DM_EMAIL_LOOKUP_REQUIRED_SCOPES = frozenset({"chat:write", "users:read", "users:read.email"})
_DM_SEND_REQUIRED_SCOPES = frozenset({"chat:write"})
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


@frozen
class PersonalSlackDestination:
    integration: IntegrationRecord
    slack_user_id: str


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


def _resolve_linked_slack_destination(
    user: User,
    by_workspace: dict[str, IntegrationRecord],
    clients: dict[int, SlackIntegration],
) -> PersonalSlackDestination | None:
    links = UserIntegration.objects.filter(
        user_id=user.id,
        kind=UserIntegration.IntegrationKind.SLACK,
    ).order_by("-created_at")
    for link in links:
        workspace_id = link.config.get("slack_team_id") if isinstance(link.config, dict) else None
        if not isinstance(workspace_id, str) or workspace_id not in by_workspace:
            continue
        integration = by_workspace[workspace_id]
        slack = _slack_client_for(integration, clients)
        if slack.missing_scopes(_DM_SEND_REQUIRED_SCOPES):
            continue
        try:
            if slack.get_user_by_id(link.integration_id) is not None:
                return PersonalSlackDestination(integration=integration, slack_user_id=link.integration_id)
        except SlackApiError:
            logger.warning(
                "signals_personal_slack_linked_member_lookup_failed",
                extra={"integration_id": integration.id, "user_id": user.id},
                exc_info=True,
            )
    return None


def _resolve_email_slack_destination(
    email: str,
    integrations: Sequence[IntegrationRecord],
    clients: dict[int, SlackIntegration],
) -> PersonalSlackDestination | None:
    matched: PersonalSlackDestination | None = None
    for integration in integrations:
        slack = _slack_client_for(integration, clients)
        if slack.missing_scopes(_DM_EMAIL_LOOKUP_REQUIRED_SCOPES):
            continue
        try:
            member_id = lookup_slack_user_id_by_email(slack, email, integration)
            if not member_id or slack.get_user_by_id(member_id) is None:
                continue
        except (SlackApiError, serializers.ValidationError):
            continue
        if matched is not None:
            return None
        matched = PersonalSlackDestination(integration=integration, slack_user_id=member_id)
    return matched


def resolve_personal_slack_destination(
    user: User,
    integrations: Sequence[IntegrationRecord],
    *,
    slack_clients: dict[int, SlackIntegration] | None = None,
) -> PersonalSlackDestination | None:
    """Resolve a PostHog user to an eligible Slack member in one of the team's connected workspaces.

    Explicit `UserIntegration` links answer first. Without one, a unique PostHog email match in a
    connected workspace answers, gated on `get_user_by_id` to block bots, guests, and Slack Connect
    outsiders. Ambiguous email matches across multiple workspaces fail closed.
    """
    if not integrations:
        return None
    clients = slack_clients if slack_clients is not None else {}
    by_workspace = {row.integration_id: row for row in integrations if row.integration_id}
    if linked := _resolve_linked_slack_destination(user, by_workspace, clients):
        return linked

    email = (user.email or "").strip()
    if not email:
        return None
    return _resolve_email_slack_destination(email, integrations, clients)


def _opted_in_user_ids(user_ids: Collection[int]) -> set[int]:
    if not user_ids:
        return set()
    return set(
        SignalUserAutonomyConfig.objects.filter(
            user_id__in=user_ids,
            personal_slack_bot_notifications_enabled=True,
        ).values_list("user_id", flat=True)
    )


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


def _capture_personal_dm_outcome(
    report: SignalReport,
    *,
    trigger: str,
    delivered: bool,
    status_key: str,
    updated_in_place: bool,
) -> None:
    try:
        team = report.team
        with ph_scoped_capture() as capture:
            capture(
                distinct_id=str(team.uuid),
                event="signals_inbox_notification_delivered",
                properties={
                    "team_id": report.team_id,
                    "report_id": str(report.id),
                    "trigger": trigger,
                    "destination": "user",
                    "target_kind": "personal_dm",
                    "status_key": status_key,
                    "updated_in_place": updated_in_place,
                    "reviewer_count": 1,
                    "delivered": delivered,
                },
                groups=groups(team.organization, team),
            )
    except Exception:
        logger.exception("Failed to capture personal DM notification event for report %s", report.id)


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


def _candidate_opted_in_users(report: SignalReport, candidate_user_ids: Collection[int] | None) -> list[User]:
    if candidate_user_ids is None:
        if report.latest_already_addressed is True:
            return []
        reviewer_ids = resolve_suggested_reviewer_user_ids(report)
    else:
        requested = set(candidate_user_ids)
        if not requested:
            return []
        reviewer_ids = set(report.team.all_users_with_access().filter(id__in=requested).values_list("id", flat=True))

    opted_in_ids = _opted_in_user_ids(reviewer_ids)
    if not opted_in_ids:
        return []
    users = list(User.objects.filter(id__in=opted_in_ids, is_active=True).order_by("id"))
    return [user for user in users if user_personal_slack_notifications_enabled(user, report.team.organization_id)]


def _deliver_personal_dm_to_user(
    report: SignalReport,
    user: User,
    destination: PersonalSlackDestination,
    payload: PersonalSlackCardPayload,
    slack: SlackIntegration,
    *,
    trigger: str,
) -> bool:
    report_id = str(report.id)
    team_id = report.team_id
    workspace_id = destination.integration.integration_id or ""
    existing = _existing_personal_dm_thread(
        team_id=team_id,
        report_id=report_id,
        slack_workspace_id=workspace_id,
        slack_user_id=destination.slack_user_id,
    )
    delivered = False
    updated_in_place = False
    try:
        if existing is not None:
            slack.client.chat_update(
                channel=existing.channel,
                ts=existing.thread_ts,
                text=payload.text,
                blocks=[],
                attachments=payload.attachments,
            )
            delivered = True
            updated_in_place = True
        else:
            response = slack.client.chat_postMessage(
                channel=destination.slack_user_id,
                text=payload.text,
                attachments=payload.attachments,
                unfurl_links=False,
                unfurl_media=False,
            )
            delivered = True
            thread_ts = response.get("ts") if hasattr(response, "get") else None
            posted_channel = response.get("channel") if hasattr(response, "get") else None
            if thread_ts and workspace_id:
                record_report_slack_thread(
                    slack_workspace_id=workspace_id,
                    team_id=team_id,
                    report_id=report_id,
                    integration_id=destination.integration.id,
                    channel=str(posted_channel or destination.slack_user_id),
                    thread_ts=str(thread_ts),
                    kind=SignalReportSlackThread.Kind.PERSONAL_DM,
                    target=destination.slack_user_id,
                    recipient_user_ids=[user.id],
                )
    except Exception:
        logger.exception(
            "Failed to deliver personal Slack bot notification",
            extra={"report_id": report_id, "team_id": team_id, "user_id": user.id},
        )
    _capture_personal_dm_outcome(
        report,
        trigger=trigger,
        delivered=delivered,
        status_key=payload.status_key,
        updated_in_place=updated_in_place,
    )
    return delivered


def dispatch_personal_slack_notifications(
    *,
    report_id: str,
    team_id: int,
    trigger: str = "report_ready",
    candidate_user_ids: Collection[int] | None = None,
) -> int:
    """Send (or update in place) personal Slack bot DM cards for eligible opted-in reviewers.

    Runs independently of the team channel and legacy per-user channel/DM routing. Returns the
    number of DM cards sent or updated.
    """
    if not assignment_side_effects_allowed(team_id=team_id, report_id=report_id):
        return 0
    report = SignalReport.objects.select_related("team__organization").filter(id=report_id, team_id=team_id).first()
    if report is None or report_is_hidden_from_inbox(team_id, report_id):
        return 0

    actionability = _latest_actionability_judgment(report)
    if report.status != SignalReport.Status.READY or actionability.get("actionability") not in _ACTIONABLE_VALUES:
        return 0

    flagged_users = _candidate_opted_in_users(report, candidate_user_ids)
    integrations = sorted(
        (row for row in IntegrationManager.slack.oauth.list(team_id) if row.integration_id),
        key=lambda row: row.id,
    )
    if not flagged_users or not integrations:
        return 0

    priority = _latest_priority(report)
    pull_requests = fetch_implementation_prs_for_reports([report_id], team_id=team_id, using="default").get(
        report_id, []
    )
    offer_implementation = _should_offer_implementation(report, actionability)
    slack_clients: dict[int, SlackIntegration] = {}
    sent = 0

    for user in flagged_users:
        if not may_read_reports(user=user, team=report.team):
            continue
        destination = resolve_personal_slack_destination(user, integrations, slack_clients=slack_clients)
        if destination is None:
            logger.info(
                "signals_personal_slack_no_mapping",
                extra={"report_id": report_id, "team_id": team_id, "user_id": user.id},
            )
            continue
        if not assignment_side_effects_allowed(team_id=team_id, report_id=report_id):
            return sent
        payload = _build_card_for_report(
            report,
            integration=destination.integration,
            priority=priority,
            pull_requests=pull_requests,
            offer_implementation=offer_implementation,
        )
        slack = _slack_client_for(destination.integration, slack_clients)
        if _deliver_personal_dm_to_user(report, user, destination, payload, slack, trigger=trigger):
            sent += 1

    return sent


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
    return any(may_read_reports(user=user, team=team) for user in team.all_users_with_access(user_uuids=user_uuids))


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
) -> bool:
    try:
        if not _thread_recipient_has_access(slack, thread, report.team):
            return False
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
        return True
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
            return False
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
        return False
    except Exception:
        logger.warning(
            "signals_personal_slack_card_update_failed",
            extra={"report_id": str(report.id), "team_id": report.team_id, "thread_id": str(thread.id)},
            exc_info=True,
        )
        return False


def sync_personal_slack_report_cards(*, team_id: int, report_id: str) -> int:
    """Update existing personal Slack bot DM cards for a report in place. Never posts new messages."""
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
    if report is None or not report.team.organization.is_active:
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

    for thread in threads:
        integration = integrations.get(thread.integration_id) if thread.integration_id is not None else None
        if integration is None or integration.integration_id != thread.slack_workspace_id:
            continue
        slack = _slack_client_for(integration, slack_clients)
        if _update_personal_dm_thread(
            report,
            thread,
            integration,
            slack,
            priority=priority,
            pull_requests=pull_requests,
            offer_implementation=offer_implementation,
        ):
            updated += 1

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
