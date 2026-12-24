"""Slack direct message to a PostHog team member, sent by the "Message team member on Slack" workflow step.

The recipient comes from a workflow variable, so Hog code chooses who receives the message. The send only
goes to an active member of the project's organization who can access the project. A value that a customer
controls therefore cannot point the PostHog bot at an arbitrary person in the Slack workspace.
"""

import re
import uuid
import hashlib
from typing import Literal

from django.db.models import QuerySet

import redis
import structlog
from prometheus_client import Counter
from slack_sdk.errors import SlackApiError

from posthog.egress.slack.client import SlackWebClient
from posthog.email import is_email_available
from posthog.helpers.email_utils import EmailLookupHandler
from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationRecord
from posthog.models.integration import SlackIntegration
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.user_integration import UserIntegration
from posthog.redis import get_client
from posthog.slack.formatting import escape_slack_mrkdwn
from posthog.user_permissions import user_can_access_team

from products.workflows.backend.facade.contracts import (
    TeamMemberSlackDm,
    TeamMemberSlackDmInFlight,
    TeamMemberSlackDmIntegrationNotFound,
    TeamMemberSlackDmLookupUnavailable,
    TeamMemberSlackDmResult,
    TeamMemberSlackDmUndeliverable,
)
from products.workflows.backend.facade.enums import TeamMemberSlackDmOutcome

logger = structlog.get_logger(__name__)

_FAILURES = Counter(
    "workflows_slack_dm_team_member_failures_total",
    "Slack DMs to a team member that failed without a clear answer: `unconfirmed` sends may or may not have "
    "arrived, and the `*_unavailable` kinds asked the worker to retry.",
    labelnames=["kind"],
)


def count_team_member_slack_dm_failure(kind: Literal["unconfirmed", "lookup_unavailable", "flag_unavailable"]) -> None:
    _FAILURES.labels(kind=kind).inc()


_SLACK_CALL_TIMEOUT_SECONDS = 5
_IN_FLIGHT_TTL_SECONDS = 6 * _SLACK_CALL_TIMEOUT_SECONDS
_SLACK_SECTION_LIMIT = 3000
# A step can be dispatched again long after its first attempt, for example when a worker dies before
# it records the result, so a sent message stays replayable for a day.
_SENT_TTL_SECONDS = 24 * 60 * 60
_IN_FLIGHT_PREFIX = "inflight:"
_SENT_PREFIX = "sent:"
_UNCONFIRMED_PREFIX = "unconfirmed:"
_TEMPORARY_LOOKUP_ERRORS = frozenset({"fatal_error", "internal_error", "request_timeout", "service_unavailable"})
_UNCONFIRMED_DETAIL = (
    "Slack did not confirm the message, so the team member may or may not have it. "
    "Check Slack before you run this step again."
)


class _SendRefused(Exception):
    pass


_UNCONFIRMED_SEND_ERRORS = frozenset({"fatal_error", "internal_error", "service_unavailable"})
_SLACK_ERROR_CODE = re.compile(r"[a-z0-9_]+")


def send_team_member_slack_dm(
    *, team_id: int, hog_flow_id: str, integration_id: int, message: TeamMemberSlackDm, idempotency_key: str
) -> TeamMemberSlackDmResult:
    team = Team.objects.filter(id=team_id).first()
    if team is None:
        raise TeamMemberSlackDmIntegrationNotFound()
    recipient = message.recipient.strip()
    if not recipient:
        return TeamMemberSlackDmResult(
            outcome=TeamMemberSlackDmOutcome.SKIPPED, detail="The recipient is empty, so no Slack message was sent."
        )

    client = get_client()
    key = f"workflows:slack_dm_team_member:v1:{hashlib.sha256(f'{team.id}:{hog_flow_id}:{idempotency_key}'.encode()).hexdigest()}"
    attempt = uuid.uuid4()
    lease = f"{_IN_FLIGHT_PREFIX}{attempt}"
    if not client.set(key, lease, nx=True, ex=_IN_FLIGHT_TTL_SECONDS):
        return _replay(_decode(client.get(key)))

    try:
        slack = _slack_integration(team_id, integration_id)
        slack_user_id = _resolve_recipient(team, slack, recipient)
    except Exception:
        _swap(client, key, lease, None)
        raise

    unconfirmed = f"{_UNCONFIRMED_PREFIX}{attempt}:{slack_user_id}"
    if not _swap(client, key, lease, unconfirmed, ex=_SENT_TTL_SECONDS):
        _swap(client, key, unconfirmed, None)
        raise TeamMemberSlackDmInFlight()
    try:
        _post(slack, team, slack_user_id, message.text)
    except _SendRefused as exc:
        _swap(client, key, unconfirmed, None)
        raise TeamMemberSlackDmUndeliverable(str(exc)) from exc
    client.set(key, f"{_SENT_PREFIX}{slack_user_id}", ex=_SENT_TTL_SECONDS)
    return TeamMemberSlackDmResult(
        outcome=TeamMemberSlackDmOutcome.SENT, detail="The message was sent.", slack_user_id=slack_user_id
    )


def _may_have_posted(exc: SlackApiError, code: str | None) -> bool:
    return (
        getattr(exc.response, "status_code", None) != 200
        or code is None
        or not _SLACK_ERROR_CODE.fullmatch(code)
        or code in _UNCONFIRMED_SEND_ERRORS
    )


def _replay(held: str) -> TeamMemberSlackDmResult:
    if held.startswith(_SENT_PREFIX):
        return TeamMemberSlackDmResult(
            outcome=TeamMemberSlackDmOutcome.SENT,
            detail="The message was already sent.",
            slack_user_id=held.removeprefix(_SENT_PREFIX),
        )
    if held.startswith(_UNCONFIRMED_PREFIX):
        raise TeamMemberSlackDmUndeliverable(_UNCONFIRMED_DETAIL)
    raise TeamMemberSlackDmInFlight()


def _slack_integration(team_id: int, integration_id: int) -> SlackIntegration:
    try:
        integration = IntegrationManager.slack.any.get(team_id, integration_id)
    except IntegrationNotFound:
        raise TeamMemberSlackDmIntegrationNotFound()
    return SlackIntegration(
        integration, source="workflows_slack_dm_team_member", timeout_seconds=_SLACK_CALL_TIMEOUT_SECONDS
    )


def _resolve_recipient(team: Team, slack: SlackIntegration, recipient: str) -> str:
    user = _resolve_team_member(team, recipient)
    slack_user_id = _resolve_slack_member(slack, slack.client, slack.integration, user)
    if slack_user_id is None:
        raise TeamMemberSlackDmUndeliverable(
            f"PostHog could not find {_display_name(user)} in this Slack workspace. Ask them to connect "
            "their Slack account to PostHog, or to use the same email address in Slack and PostHog."
        )
    return slack_user_id


def _post(slack: SlackIntegration, team: Team, slack_user_id: str, text: str) -> None:
    try:
        slack.client.chat_postMessage(
            channel=slack_user_id,
            text=escape_slack_mrkdwn(text),
            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": section}} for section in _sections(text)],
            unfurl_links=False,
            unfurl_media=False,
        )
    except SlackApiError as exc:
        code = _slack_error_code(exc)
        if not _is_rate_limited(exc) and _may_have_posted(exc, code):
            count_team_member_slack_dm_failure("unconfirmed")
            logger.warning("slack_dm_team_member_outcome_unknown", team_id=team.id, error=code)
            raise TeamMemberSlackDmUndeliverable(_UNCONFIRMED_DETAIL) from exc
        logger.warning("slack_dm_team_member_failed", team_id=team.id, error=code)
        raise _SendRefused(_rate_limit_detail(exc) or f"Slack refused the message ({code}).") from exc
    except Exception as exc:
        count_team_member_slack_dm_failure("unconfirmed")
        logger.warning("slack_dm_team_member_outcome_unknown", team_id=team.id, exc_info=True)
        raise TeamMemberSlackDmUndeliverable(_UNCONFIRMED_DETAIL) from exc


def _resolve_team_member(team: Team, recipient: str) -> User:
    """The active organization member that an email address or PostHog user id names."""
    memberships = OrganizationMembership.objects.filter(
        organization_id=team.organization_id, user__is_active=True
    ).select_related("user")
    if "@" in recipient:
        membership = _membership_by_email(memberships, recipient)
    elif recipient.isascii() and recipient.isdigit():
        membership = memberships.filter(user_id=int(recipient)).first()
    else:
        try:
            membership = memberships.filter(user__uuid=uuid.UUID(recipient)).first()
        except ValueError:
            raise TeamMemberSlackDmUndeliverable(
                f"The recipient '{recipient}' is not an email address or a PostHog user ID."
            )
    if membership is None or not user_can_access_team(membership.user, team):
        raise TeamMemberSlackDmUndeliverable(
            f"The recipient '{recipient}' is not a member of this project, so PostHog did not message them."
        )
    return membership.user


def _membership_by_email(memberships: QuerySet[OrganizationMembership], email: str) -> OrganizationMembership | None:
    users = EmailLookupHandler.users_matching_email(email, User.objects.filter(id__in=memberships.values("user_id")))
    matches = list(memberships.filter(user__in=users)[:2])
    if len(matches) > 1:
        raise TeamMemberSlackDmUndeliverable(
            f"More than one member of this project uses the email address '{email}'. Use their PostHog user ID."
        )
    return matches[0] if matches else None


def _resolve_slack_member(
    slack: SlackIntegration, client: SlackWebClient, integration: IntegrationRecord, user: User
) -> str | None:
    """The user's Slack member id in this workspace, or None when they cannot receive a DM.

    The Slack account the user linked to PostHog decides when there is one, even when Slack no longer
    lets it receive a DM, because the email address may now belong to someone else in Slack. Without a
    link, their PostHog email against the workspace directory finds them, so the step works before
    anyone links an account. That needs an instance that sends email, where a changed email address
    counts only once its owner verifies it, and an email address not known to be unverified. `get_user_by_id` then rejects bots, guests, deactivated members, and Slack
    Connect members whose home workspace is another one. `users.lookupByEmail` also returns Slack Connect
    members, whose profile email is set by another workspace's admin.
    """
    try:
        linked = _linked_slack_member_id(user, integration)
        if linked:
            return linked if slack.get_user_by_id(linked) else None
        if not is_email_available() or user.is_email_verified is False:
            return None
        by_email = _slack_member_id_by_email(client, user.email)
        return by_email if by_email and slack.get_user_by_id(by_email) else None
    except SlackApiError as exc:
        _raise_if_rate_limited(exc)
        if _is_temporary_lookup_error(exc):
            count_team_member_slack_dm_failure("lookup_unavailable")
            logger.warning(
                "slack_dm_team_member_lookup_unavailable",
                error=_slack_error_code(exc),
                status_code=getattr(exc.response, "status_code", None),
            )
            raise TeamMemberSlackDmLookupUnavailable() from exc
        if _slack_error_code(exc) == "missing_scope":
            raise TeamMemberSlackDmUndeliverable(
                "PostHog cannot look up members in this Slack workspace. Reconnect Slack to give it the "
                "users:read and users:read.email permissions."
            ) from exc
        raise TeamMemberSlackDmUndeliverable(
            f"Slack did not answer the member lookup ({_slack_error_code(exc) or 'unknown error'})."
        ) from exc
    except OSError as exc:
        count_team_member_slack_dm_failure("lookup_unavailable")
        logger.warning("slack_dm_team_member_lookup_unavailable", error=type(exc).__name__)
        raise TeamMemberSlackDmLookupUnavailable() from exc


def _linked_slack_member_id(user: User, integration: IntegrationRecord) -> str | None:
    link = (
        UserIntegration.objects.filter(
            user=user,
            kind=UserIntegration.IntegrationKind.SLACK,
            config__slack_team_id=integration.integration_id,
        )
        .order_by("-created_at")
        .first()
    )
    return link.integration_id if link else None


def _slack_member_id_by_email(client: SlackWebClient, email: str) -> str | None:
    if not email:
        return None
    try:
        response = client.users_lookupByEmail(email=email)
    except SlackApiError as exc:
        if _slack_error_code(exc) == "users_not_found":
            return None
        raise
    user = response.get("user") or {}
    return str(user["id"]) if user.get("id") else None


def _swap(client: redis.Redis, key: str, expected: str, new_value: str | None, ex: int | None = None) -> bool:
    with client.pipeline() as pipe:
        try:
            pipe.watch(key)
            if _decode(pipe.get(key)) != expected:
                pipe.unwatch()
                return False
            pipe.multi()
            if new_value is None:
                pipe.delete(key)
            else:
                pipe.set(key, new_value, ex=ex)
            pipe.execute()
            return True
        except redis.WatchError:
            return False


def _decode(value: object) -> str:
    if value is None:
        return ""
    return value.decode() if isinstance(value, bytes) else str(value)


def _slack_error_code(exc: SlackApiError) -> str | None:
    data = getattr(exc.response, "data", None)
    code = data.get("error") if isinstance(data, dict) else None
    return code if isinstance(code, str) else None


def _is_temporary_lookup_error(exc: SlackApiError) -> bool:
    return (
        _slack_error_code(exc) in _TEMPORARY_LOOKUP_ERRORS or (getattr(exc.response, "status_code", None) or 0) >= 500
    )


def _is_rate_limited(exc: SlackApiError) -> bool:
    return (
        _slack_error_code(exc) in ("rate_limited", "ratelimited") or getattr(exc.response, "status_code", None) == 429
    )


def _raise_if_rate_limited(exc: SlackApiError) -> None:
    detail = _rate_limit_detail(exc)
    if detail:
        raise TeamMemberSlackDmUndeliverable(detail) from exc


def _rate_limit_detail(exc: SlackApiError) -> str | None:
    if not _is_rate_limited(exc):
        return None
    retry_after = exc.response.headers.get("Retry-After", "a few")
    return f"Slack is rate limiting PostHog in this workspace. Run the step again in {retry_after} seconds."


def _display_name(user: User) -> str:
    return f"{user.first_name} {user.last_name}".strip() or user.email


def _sections(text: str) -> list[str]:
    sections: list[str] = []
    current = ""
    for char in text:
        escaped = escape_slack_mrkdwn(char)
        if len(current) + len(escaped) > _SLACK_SECTION_LIMIT:
            sections.append(current)
            current = ""
        current += escaped
    return [*sections, current]
