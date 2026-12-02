"""A person signs in with a PostHog account outside the workspace's organization, so the link fails. They can then ask
the admins of that organization in Slack to invite them."""

from django.core import signing
from django.core.cache import cache

import structlog
from slack_sdk.errors import SlackApiError

from posthog.models.integration import SlackIntegration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.user import User
from posthog.utils import absolute_uri

from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.logic.onboarding.actions import INVITE_REQUEST_ACTION_ID, button, link_button
from products.slack_app.backend.logic.onboarding.step import OnboardingContext
from products.slack_app.backend.services.slack_messages import section_block
from products.slack_app.backend.services.slack_user_oauth import linked_slack_user_ids
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration

logger = structlog.get_logger(__name__)

# pinned: analytics event name, renaming breaks dashboards
INVITE_REQUESTED_EVENT = "slack app invite requested"
MEMBERS_SETTINGS_PATH = "/settings/organization-members"
_REQUEST_SALT = "slack_app_invite_request"
_REQUEST_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
_REQUEST_COOLDOWN_SECONDS = 24 * 60 * 60
# Slack waits 3 seconds for the click response, and each admin costs one Slack call before the response.
_MAX_ADMINS = 5


def _mrkdwn(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _encode_request(posthog_user: User, slack_user_id: str) -> str:
    return signing.dumps({"user": posthog_user.id, "slack_user": slack_user_id}, salt=_REQUEST_SALT)


def _requester(token: object, slack_user_id: str) -> User | None:
    """The signature stops a click from naming another PostHog account. The Slack user must be the person the
    message went to."""
    if not isinstance(token, str):
        return None
    try:
        request = signing.loads(token, salt=_REQUEST_SALT, max_age=_REQUEST_MAX_AGE_SECONDS)
    except signing.BadSignature:
        return None
    if not isinstance(request, dict) or request.get("slack_user") != slack_user_id:
        return None
    return User.objects.filter(id=request.get("user"), is_active=True).first()


def post_org_mismatch_message(integration: WorkspaceIntegration, slack_user_id: str, posthog_user: User) -> None:
    """Never raises, because the browser already shows the person the error."""
    try:
        ctx = OnboardingContext(integration=integration, slack_user_id=slack_user_id)
        organization = _mrkdwn(integration.team.organization.name)
        email = _mrkdwn(posthog_user.email)
        text = (
            f"You signed in to PostHog as {email}. That account isn't a member of {organization}, "
            "the PostHog organization for this Slack workspace.\n"
            f"If you have another PostHog account in {organization}, sign in with it and link again. "
            f"If not, ask the admins of {organization} to invite you. I send them your email address."
        )
        ask = button(
            ctx,
            "Ask an admin to invite me",
            INVITE_REQUEST_ACTION_ID,
            primary=True,
            request=_encode_request(posthog_user, slack_user_id),
        )
        SlackIntegration(integration).client.chat_postMessage(
            channel=slack_user_id,
            text=text,
            blocks=[
                section_block(text),
                {"type": "actions", "elements": [ask, link_button(ctx, "Link again", source="org_mismatch")]},
            ],
        )
    except Exception:
        logger.warning("slack_app_org_mismatch_message_failed", slack_user_id=slack_user_id, exc_info=True)


def _admin_slack_user_ids(organization: Organization, slack_team_id: str) -> list[str]:
    admin_ids = (
        OrganizationMembership.objects.with_effective_level()
        .filter(organization=organization, resolved_level__gte=OrganizationMembership.Level.ADMIN)
        .values_list("user_id", flat=True)
    )
    return linked_slack_user_ids(user_ids=admin_ids, slack_team_id=slack_team_id)[:_MAX_ADMINS]


def _notify_admins(
    integration: WorkspaceIntegration, organization: Organization, requester: User, requester_slack_user_id: str
) -> int:
    email = _mrkdwn(requester.email)
    name = _mrkdwn(organization.name)
    text = (
        f"<@{requester_slack_user_id}> wants to use PostHog in Slack, but their PostHog account {email} "
        f"isn't a member of {name}. To give them access, invite {email} to {name}."
    )
    invite = {
        "type": "button",
        "text": {"type": "plain_text", "text": "Invite in PostHog"},
        "url": absolute_uri(MEMBERS_SETTINGS_PATH),
    }
    client = SlackIntegration(integration).client
    notified = 0
    for admin_slack_user_id in _admin_slack_user_ids(organization, integration.integration_id):
        try:
            client.chat_postMessage(
                channel=admin_slack_user_id,
                text=text,
                blocks=[section_block(text), {"type": "actions", "elements": [invite]}],
            )
            notified += 1
        except SlackApiError:
            logger.warning("slack_app_invite_request_admin_dm_failed", admin_slack_user_id=admin_slack_user_id)
    return notified


def request_invite(ctx: OnboardingContext, token: object) -> str:
    """Ask the organization's admins who linked Slack to invite the person, and return the reply for the person."""
    requester = _requester(token, ctx.slack_user_id)
    if requester is None:
        return "This request has expired. Click Link again to start again."
    organization = ctx.integration.team.organization
    name = _mrkdwn(organization.name)
    email = _mrkdwn(requester.email)
    if OrganizationMembership.objects.filter(user=requester, organization=organization).exists():
        return f"You're already a member of {name}. Click Link again to link your account."
    cooldown_key = f"slack_app:invite_request:{organization.id}:{requester.id}"
    if not cache.add(cooldown_key, True, timeout=_REQUEST_COOLDOWN_SECONDS):
        return f"You already asked the admins of {name} to invite you. You can ask again tomorrow."

    notified = _notify_admins(ctx.integration, organization, requester, ctx.slack_user_id)
    capture_slack_event(
        ctx.integration,
        INVITE_REQUESTED_EVENT,
        slack_user_id=ctx.slack_user_id,
        posthog_user=requester,
        admins_notified=notified,
    )
    if notified == 0:
        # Nobody got the request, so the person can try again after an admin links Slack.
        cache.delete(cooldown_key)
        return (
            f"No admin of {name} has linked a Slack account to PostHog, so I can't ask them for you. "
            f"Ask an admin of {name} to invite {email} in PostHog."
        )
    return f"I asked the admins of {name} to invite {email}. After you accept the invite, click Link again."
