"""Slack direct message to a PostHog team member, sent by the "Message team member on Slack" workflow step.

The recipient comes from a workflow variable, so Hog code chooses who receives the message. The send only
goes to an active member of the project's organization who can access the project. A value that a customer
controls therefore cannot point the PostHog bot at an arbitrary person in the Slack workspace.
"""

import uuid
import hashlib

import redis
import structlog
from slack_sdk.errors import SlackApiError

from posthog.egress.slack.client import SlackWebClient
from posthog.models.integration import Integration, SlackIntegration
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
    TeamMemberSlackDmResult,
    TeamMemberSlackDmUndeliverable,
)
from products.workflows.backend.facade.enums import TeamMemberSlackDmOutcome

logger = structlog.get_logger(__name__)

_SLACK_CALL_TIMEOUT_SECONDS = 5
_IN_FLIGHT_TTL_SECONDS = 6 * _SLACK_CALL_TIMEOUT_SECONDS
_SLACK_SECTION_LIMIT = 3000
# A step can be dispatched again long after its first attempt, for example when a worker dies before
# it records the result, so a sent message stays replayable for a day.
_SENT_TTL_SECONDS = 24 * 60 * 60
_IN_FLIGHT_PREFIX = "inflight:"
_SENT_PREFIX = "sent:"
_UNCONFIRMED_PREFIX = "unconfirmed:"
_UNCONFIRMED_DETAIL = (
    "Slack did not confirm the message, so the team member may or may not have it. "
    "Check Slack before you run this step again."
)


class _SendOutcomeUnknown(Exception):
    def __init__(self, slack_user_id: str) -> None:
        super().__init__(slack_user_id)
        self.slack_user_id = slack_user_id


def send_team_member_slack_dm(
    *, team_id: int, integration_id: int, message: TeamMemberSlackDm, idempotency_key: str
) -> TeamMemberSlackDmResult:
    team = Team.objects.filter(id=team_id).first()
    integration = Integration.objects.filter(
        id=integration_id, team_id=team_id, kind=Integration.IntegrationKind.SLACK
    ).first()
    if team is None or integration is None:
        raise TeamMemberSlackDmIntegrationNotFound()

    # The worker retries a request whose response it never received. A Slack message cannot be
    # taken back, so the retry must not send a second one.
    client = get_client()
    key = f"workflows:slack_dm_team_member:v1:{hashlib.sha256(f'{team.id}:{idempotency_key}'.encode()).hexdigest()}"
    token = f"{_IN_FLIGHT_PREFIX}{uuid.uuid4()}"
    if not client.set(key, token, nx=True, ex=_IN_FLIGHT_TTL_SECONDS):
        held = _decode(client.get(key))
        if held.startswith(_SENT_PREFIX):
            return TeamMemberSlackDmResult(
                outcome=TeamMemberSlackDmOutcome.SENT,
                detail="The message was already sent.",
                slack_user_id=held.removeprefix(_SENT_PREFIX),
            )
        if held.startswith(_UNCONFIRMED_PREFIX):
            raise TeamMemberSlackDmUndeliverable(_UNCONFIRMED_DETAIL)
        raise TeamMemberSlackDmInFlight()

    try:
        slack_user_id = _deliver(team=team, integration=integration, message=message)
    except _SendOutcomeUnknown as exc:
        client.set(key, f"{_UNCONFIRMED_PREFIX}{exc.slack_user_id}", ex=_SENT_TTL_SECONDS)
        raise TeamMemberSlackDmUndeliverable(_UNCONFIRMED_DETAIL) from exc
    except Exception:
        _release(client, key, token)
        raise

    if slack_user_id is None:
        _release(client, key, token)
        return TeamMemberSlackDmResult(
            outcome=TeamMemberSlackDmOutcome.SKIPPED, detail="The recipient is empty, so no Slack message was sent."
        )
    client.set(key, f"{_SENT_PREFIX}{slack_user_id}", ex=_SENT_TTL_SECONDS)
    return TeamMemberSlackDmResult(
        outcome=TeamMemberSlackDmOutcome.SENT, detail="The message was sent.", slack_user_id=slack_user_id
    )


def _deliver(*, team: Team, integration: Integration, message: TeamMemberSlackDm) -> str | None:
    """Send the message and return the Slack member id it went to, or None when the recipient is empty."""
    recipient = message.recipient.strip()
    if not recipient:
        return None
    user = _resolve_team_member(team, recipient)

    slack = SlackIntegration(
        integration, source="workflows_slack_dm_team_member", timeout_seconds=_SLACK_CALL_TIMEOUT_SECONDS
    )
    client = slack.client
    slack_user_id = _resolve_slack_member(slack, client, integration, user)
    if slack_user_id is None:
        raise TeamMemberSlackDmUndeliverable(
            f"PostHog could not find {_display_name(user)} in this Slack workspace. Ask them to connect "
            "their Slack account to PostHog, or to use the same email address in Slack and PostHog."
        )

    # The text is rendered from workflow variables, which can carry customer-controlled values.
    # Escaping stops those from becoming disguised links or mentions in a message from the PostHog bot.
    try:
        client.chat_postMessage(
            channel=slack_user_id,
            text=escape_slack_mrkdwn(message.text),
            blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text": section}} for section in _sections(message.text)
            ],
            unfurl_links=False,
        )
    except SlackApiError as exc:
        _raise_if_rate_limited(exc)
        logger.warning("slack_dm_team_member_failed", team_id=team.id, error=_slack_error_code(exc))
        raise TeamMemberSlackDmUndeliverable(
            f"Slack refused the message ({_slack_error_code(exc) or 'unknown error'})."
        ) from exc
    except Exception as exc:
        logger.warning("slack_dm_team_member_outcome_unknown", team_id=team.id, exc_info=True)
        raise _SendOutcomeUnknown(slack_user_id) from exc
    return slack_user_id


def _resolve_team_member(team: Team, recipient: str) -> User:
    """The active organization member that an email address or PostHog user id names."""
    memberships = OrganizationMembership.objects.filter(
        organization_id=team.organization_id, user__is_active=True
    ).select_related("user")
    if "@" in recipient:
        # Profile emails often differ in case from the stored PostHog email.
        membership = memberships.filter(user__email__iexact=recipient).first()
    elif recipient.isdigit():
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


def _resolve_slack_member(
    slack: SlackIntegration, client: SlackWebClient, integration: Integration, user: User
) -> str | None:
    """The user's Slack member id in this workspace, or None when they cannot receive a DM.

    The Slack account the user linked to PostHog answers first. Their PostHog email against the
    workspace directory is the fallback, so the step works before anyone links an account.
    `get_user_by_id` then rejects bots, guests, deactivated members, and Slack Connect members whose
    home workspace is another one. `users.lookupByEmail` also returns Slack Connect members, whose
    profile email is set by another workspace's admin.
    """
    try:
        member_id = _linked_slack_member_id(user, integration) or _slack_member_id_by_email(client, user.email)
        if not member_id:
            return None
        return member_id if slack.get_user_by_id(member_id) else None
    except SlackApiError as exc:
        _raise_if_rate_limited(exc)
        if _slack_error_code(exc) == "missing_scope":
            raise TeamMemberSlackDmUndeliverable(
                "PostHog cannot look up members in this Slack workspace. Reconnect Slack to give it the "
                "users:read and users:read.email permissions."
            ) from exc
        raise TeamMemberSlackDmUndeliverable(
            f"Slack did not answer the member lookup ({_slack_error_code(exc) or 'unknown error'})."
        ) from exc


def _linked_slack_member_id(user: User, integration: Integration) -> str | None:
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


def _release(client: redis.Redis, key: str, token: str) -> None:
    """Free the reservation so an immediate retry can send, unless another attempt took it over."""
    if _decode(client.get(key)) == token:
        client.delete(key)


def _decode(value: object) -> str:
    if value is None:
        return ""
    return value.decode() if isinstance(value, bytes) else str(value)


def _slack_error_code(exc: SlackApiError) -> str | None:
    return exc.response.get("error") if exc.response else None


def _raise_if_rate_limited(exc: SlackApiError) -> None:
    if _slack_error_code(exc) == "ratelimited":
        retry_after = exc.response.headers.get("Retry-After", "a few")
        raise TeamMemberSlackDmUndeliverable(
            f"Slack is rate limiting PostHog in this workspace. Run the step again in {retry_after} seconds."
        ) from exc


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
