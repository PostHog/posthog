"""Slack user-identity OAuth + linked-user resolution.

Single home for the whole user-link feature surface:

* Feature flag check + linked-user lookup, used by inbound event resolvers
  (``resolve_slack_user`` etc.) before falling back to email matching.
* Signed-state Pydantic models (``InviteToken``, ``CallbackState``) that
  flow through Slack's OAuth redirects.
* The Sign-in-with-Slack (OpenID Connect) dance: authorize URL builder,
  code exchange, ``openid.connect.userInfo`` call, kept thin and pure so
  the view layer can compose it with login state / templates / follow-up
  messages.
* Block Kit invite-message poster the resolver uses when email matching
  fails and the user has a recovery affordance to offer.

Distinct from the workspace install flow in
``posthog.models.integration.OauthIntegration``: that one mints workspace-
level bot tokens and persists them as an ``Integration`` row. This one runs
Slack's OIDC sign-in flow (``scope=openid email profile``) and stores the
resulting credential on a ``UserIntegration(kind="slack")`` row in symmetry
with the GitHub personal integration.
"""

from collections.abc import Iterable
from dataclasses import field
from typing import Any, Literal, TypeVar
from urllib.parse import urlencode
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.db.models import QuerySet

import structlog
from pydantic import BaseModel, ValidationError
from slack_sdk.errors import SlackApiError, SlackClientError

from posthog.credentials_service.callers import CredentialsCaller
from posthog.credentials_service.errors import CredentialsServiceFailure
from posthog.credentials_service.instance_settings import get_many_or_instance_settings
from posthog.dataclasses import frozen
from posthog.egress.slack.client import SlackWebClient as WebClient
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User
from posthog.models.user_integration import SLACK_OPTIONAL_USER_SCOPES, UserIntegration, slack_link_scopes

logger = structlog.get_logger(__name__)


def _slack_links(*, slack_user_id: str, slack_team_id: str) -> QuerySet[UserIntegration]:
    """Links of active PostHog users to this Slack identity, most recently linked first."""
    return UserIntegration.objects.filter(
        kind=UserIntegration.IntegrationKind.SLACK,
        integration_id=slack_user_id,
        config__slack_team_id=slack_team_id,
        user__is_active=True,
    ).order_by("-created_at")


def linked_slack_user_id(*, user: User, slack_team_id: str) -> str | None:
    """The Slack user this PostHog user linked in this workspace, most recently linked first."""
    return (
        UserIntegration.objects.filter(
            kind=UserIntegration.IntegrationKind.SLACK, user=user, config__slack_team_id=slack_team_id
        )
        .order_by("-created_at")
        .values_list("integration_id", flat=True)
        .first()
    )


def linked_slack_user_ids(*, user_ids: QuerySet[Any] | list[int], slack_team_id: str) -> list[str]:
    """The Slack users that these active PostHog users linked in this workspace."""
    return sorted(
        set(
            UserIntegration.objects.filter(
                kind=UserIntegration.IntegrationKind.SLACK,
                user_id__in=user_ids,
                user__is_active=True,
                config__slack_team_id=slack_team_id,
            ).values_list("integration_id", flat=True)
        )
    )


def linked_slack_user_ids_by_user(*, user_ids: Iterable[int], slack_team_id: str) -> dict[int, str]:
    """Map each PostHog user id to their most recently linked Slack user id in this workspace."""
    ids = list(user_ids)
    if not ids or not slack_team_id:
        return {}
    rows = (
        UserIntegration.objects.filter(
            kind=UserIntegration.IntegrationKind.SLACK,
            user_id__in=ids,
            config__slack_team_id=slack_team_id,
        )
        .order_by("-created_at")
        .values_list("user_id", "integration_id")
    )
    linked: dict[int, str] = {}
    for user_id, integration_id in rows:
        if user_id not in linked and integration_id:
            linked[user_id] = integration_id
    return linked


def granted_user_scopes(user_scopes: str) -> frozenset[str]:
    return frozenset(user_scopes.replace(",", " ").split())


@frozen
class LinkedUserToken:
    access_token: str = field(repr=False)
    scopes: frozenset[str]
    user_distinct_id: str | None


def linked_user_token(*, slack_user_id: str, slack_team_id: str) -> LinkedUserToken | None:
    """The user token of the most recent link, with the scopes Slack granted it."""
    link = _slack_links(slack_user_id=slack_user_id, slack_team_id=slack_team_id).select_related("user").first()
    token = (link.sensitive_config or {}).get("user_access_token") if link else None
    if link is None or not token:
        return None
    return LinkedUserToken(access_token=token, scopes=slack_link_scopes(link), user_distinct_id=link.user.distinct_id)


def linked_posthog_distinct_id(*, slack_user_id: str, slack_team_id: str) -> str | None:
    """The distinct id of the PostHog user behind the most recent active link to this Slack identity, in any
    organization. A flag gate deciding for a Slack user takes this, and falls back to the workspace before the link."""
    return (
        _slack_links(slack_user_id=slack_user_id, slack_team_id=slack_team_id)
        .values_list("user__distinct_id", flat=True)
        .first()
    )


def linked_posthog_user_ids(*, slack_user_id: str, slack_team_id: str) -> list[int]:
    """Active PostHog users linked to this Slack identity, most recently linked first.

    Unlike ``find_linked_posthog_user`` this keeps every link, for a caller that picks the account
    by project, such as a pull request command.
    """
    return list(
        _slack_links(slack_user_id=slack_user_id, slack_team_id=slack_team_id).values_list("user_id", flat=True)
    )


def find_linked_posthog_user(
    *,
    slack_user_id: str,
    slack_team_id: str,
    candidate_org_ids: set[UUID],
) -> User | None:
    """Return the PostHog ``User`` linked to this Slack identity, scoped to the
    organizations connected to this workspace.

    Multiple PostHog users may legitimately link to the same Slack identity
    (e.g. one Slack account → personal + work PostHog accounts). When more
    than one matching row passes the org-scope check, we return the
    **most-recently-linked** one — they just authenticated, presumably with
    intent — and emit a warn-log so the rare collision is visible in prod.

    Deactivated accounts are dropped before that pick, so an offboarded person
    can't be reached through a Slack identity that still points at them, and a
    stale link of theirs can't hide a colleague's older active one.

    Returns ``None`` when no link exists or none of the linked users are active
    members of a connected org. Caller still owns the access-level
    (``effective_membership_level``) check on the resolved user.
    """
    if not slack_user_id or not slack_team_id or not candidate_org_ids:
        return None
    # Split the lookup into two queries — the JSON match on `UserIntegration`
    # followed by an org-membership check — instead of a single cross-table
    # join. The chained `user__organization_memberships__organization_id__in`
    # lookup gets rejected by Django when one of the joined models lives on
    # a different database (which `User` does in PostHog's deployment), so a
    # straight-line equivalent keeps the query portable across routers.
    try:
        links = list(_slack_links(slack_user_id=slack_user_id, slack_team_id=slack_team_id).select_related("user"))
        if not links:
            return None
        # Org-scope filter as a set lookup so we keep the per-row iteration
        # below in stable most-recent-first order without a second per-row query.
        user_ids = [link.user_id for link in links if link.user is not None]
        accessible_user_ids = set(
            OrganizationMembership.objects.filter(
                user_id__in=user_ids, organization_id__in=candidate_org_ids
            ).values_list("user_id", flat=True)
        )
        if not accessible_user_ids:
            return None
        if len(links) > 1:
            # Telemetry for the multi-link ambiguity case. Picking
            # most-recent is deliberate but it's worth seeing how often
            # this fires — if it's common, the linking flow needs harder
            # guard rails (or a DB-level partial unique constraint).
            logger.warning(
                "slack_app_user_link_multiple_matches",
                slack_user_id=slack_user_id,
                slack_team_id=slack_team_id,
                link_count=len(links),
                accessible_count=len(accessible_user_ids),
            )
        for link in links:
            if link.user_id in accessible_user_ids:
                return link.user
        return None
    except Exception:
        logger.warning(
            "slack_app_user_link_lookup_failed",
            slack_user_id=slack_user_id,
            slack_team_id=slack_team_id,
            exc_info=True,
        )
        return None


# ---------------------------------------------------------------------------
# Signed-state Pydantic models
# ---------------------------------------------------------------------------

# Invite tokens carry the Slack-side context (user id, workspace, thread) to
# the PostHog authorize view. The token grants no access: the callback checks
# the PostHog session, the Slack identity and the organization membership
# before it writes a link. Slack keeps the button in DMs, threads and App Home,
# and people often read those days later, so a short expiry breaks the button
# before it is used. The expiry stays finite because a signed token cannot be
# revoked, and an old button can point to a workspace or team that changed.
INVITE_TOKEN_SALT = "slack_user_link_invite"
INVITE_TOKEN_MAX_AGE_SECONDS = 7 * 24 * 60 * 60

# Distinct salt from the invite token: an invite leaked from a Slack DM must
# not be replayable as a callback state.
CALLBACK_STATE_SALT = "slack_user_link_oauth"
CALLBACK_STATE_MAX_AGE_SECONDS = 15 * 60

# pinned: analytics property values on "slack app user link failed", renaming breaks dashboards
SignedStateFailureCause = Literal["missing", "expired", "bad_signature", "invalid_payload"]


@frozen
class SignedStateFailure:
    """Why an invite token or callback state did not decode.

    The ids are set only for ``expired``. Django checks the signature before the age, so the ids of
    an expired token are authentic. Use them to attribute the failure, never to continue the flow.
    ``posthog_user_id`` is set only for a callback state, which names the user who started the flow.
    """

    cause: SignedStateFailureCause
    slack_team_id: str | None = None
    posthog_team_id: int | None = None
    posthog_user_id: int | None = None


_SignedModel = TypeVar("_SignedModel", bound=BaseModel)


def _decode_signed(
    model: type[_SignedModel], token: str, *, salt: str, max_age: int
) -> _SignedModel | SignedStateFailure:
    if not token:
        return SignedStateFailure(cause="missing")
    try:
        payload = signing.loads(token, salt=salt, max_age=max_age)
    # `SignatureExpired` subclasses `BadSignature`, so it must be caught first.
    except signing.SignatureExpired:
        return _expired_failure(token, salt=salt)
    except signing.BadSignature:
        return SignedStateFailure(cause="bad_signature")
    if not isinstance(payload, dict):
        return SignedStateFailure(cause="invalid_payload")
    try:
        return model.model_validate(payload)
    except ValidationError:
        return SignedStateFailure(cause="invalid_payload")


def _expired_failure(token: str, *, salt: str) -> SignedStateFailure:
    try:
        payload = signing.loads(token, salt=salt)
    except signing.BadSignature:
        return SignedStateFailure(cause="expired")
    if not isinstance(payload, dict):
        return SignedStateFailure(cause="expired")
    slack_team_id = payload.get("slack_team_id")
    posthog_team_id = payload.get("posthog_team_id")
    posthog_user_id = payload.get("posthog_user_id")
    return SignedStateFailure(
        cause="expired",
        slack_team_id=slack_team_id if isinstance(slack_team_id, str) else None,
        posthog_team_id=posthog_team_id if isinstance(posthog_team_id, int) else None,
        posthog_user_id=posthog_user_id if isinstance(posthog_user_id, int) else None,
    )


class InviteToken(BaseModel):
    """Slack-side invite payload signed into the URL on the "Link my PostHog
    account" button. Decoded by the authorize view to learn which workspace
    to link against and how to get the user back to the right Slack thread
    after the OAuth dance.

    ``slack_user_id`` is only present on Slack-DM-initiated invites (we knew
    who triggered the matching failure). Settings-initiated invites omit it
    because the user hasn't authenticated to Slack yet — we'll learn their
    identity only from the OAuth callback.
    """

    slack_team_id: str
    posthog_team_id: int
    slack_user_id: str | None = None
    channel: str | None = None
    thread_ts: str | None = None

    def encode(self) -> str:
        return signing.dumps(self.model_dump(exclude_none=True), salt=INVITE_TOKEN_SALT, compress=True)

    @classmethod
    def decode(cls, token: str) -> "InviteToken | SignedStateFailure":
        """Return a ``SignedStateFailure`` on a missing, bad, expired, or malformed token
        so callers can render a friendly error instead of throwing."""
        return _decode_signed(cls, token, salt=INVITE_TOKEN_SALT, max_age=INVITE_TOKEN_MAX_AGE_SECONDS)


class CallbackState(BaseModel):
    """State we round-trip through Slack's authorize endpoint. Carries the
    invite context plus the PostHog user who started the flow, so the
    callback can attribute the link to the right account even if the user
    swaps browsers mid-flow.
    """

    slack_team_id: str
    posthog_team_id: int
    posthog_user_id: int
    slack_user_id: str | None = None
    channel: str | None = None
    thread_ts: str | None = None
    # The callback must exchange the code at the endpoint that issued it.
    search_scopes: bool = False

    def encode(self) -> str:
        return signing.dumps(self.model_dump(exclude_none=True), salt=CALLBACK_STATE_SALT, compress=True)

    @classmethod
    def decode(cls, token: str) -> "CallbackState | SignedStateFailure":
        return _decode_signed(cls, token, salt=CALLBACK_STATE_SALT, max_age=CALLBACK_STATE_MAX_AGE_SECONDS)


def build_invite_url(
    *,
    slack_user_id: str | None,
    slack_team_id: str,
    posthog_team_id: int,
    channel: str | None,
    thread_ts: str | None,
) -> str:
    """Full https URL the Slack button opens. Routes through PostHog's
    ``SITE_URL`` so a workspace in a region different from the one that
    received the event still lands on the right instance after the proxy.
    """
    token = InviteToken(
        slack_team_id=slack_team_id,
        posthog_team_id=posthog_team_id,
        slack_user_id=slack_user_id,
        channel=channel,
        thread_ts=thread_ts,
    ).encode()
    base = settings.SITE_URL.rstrip("/")
    return f"{base}/complete/slack-link/start/?{urlencode({'state': token})}"


# ---------------------------------------------------------------------------
# Sign-in-with-Slack (OpenID Connect) flow
# ---------------------------------------------------------------------------

SLACK_AUTHORIZE_URL = "https://slack.com/openid/connect/authorize"

# `openid` identifies the user (`https://slack.com/user_id` + `team_id`
# claims) — the bare minimum we need to bind a Slack user to a PostHog user.
# `email` powers the support diagnostics field stored alongside the link;
# `profile` adds the team name. The legacy `identity.*` user scopes these
# replace are rejected by Slack Marketplace review.
OIDC_SCOPES = "openid email profile"

SLACK_OAUTH_V2_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
# The search scopes let the work focus read the person's recent messages with `assistant.search.context`.
# `users:read.email` keeps the email that the OIDC link stores for support.
SEARCH_USER_SCOPES = ("search:read.public", "search:read.users", "users:read", "users:read.email")
OPTIONAL_SEARCH_USER_SCOPES = tuple(sorted(SLACK_OPTIONAL_USER_SCOPES))


class SlackUserOAuthError(Exception):
    """Raised when the OAuth exchange or identity fetch fails. The view
    catches this and redirects back to settings with an error param."""


class SlackIdentity(BaseModel):
    """Result of ``openid.connect.token`` + ``openid.connect.userInfo``.

    ``user_refresh_token`` is only populated when the Slack app has
    ``token_rotation_enabled``; with rotation off (today) Slack omits the
    field from the OAuth response. Capturing it defensively means the
    callback shape doesn't change the day rotation gets flipped on.
    """

    slack_user_id: str
    slack_team_id: str
    slack_team_name: str | None = None
    slack_email: str | None = None
    user_access_token: str
    user_refresh_token: str | None = None
    # What Slack actually granted, space-delimited. Normally OIDC_SCOPES verbatim —
    # the consent screen grants them together — so this is a record of what an older
    # link was created with rather than something to branch on.
    user_scopes: str = ""


def _credentials() -> tuple[str, str]:
    """Resolve Slack app credentials at call time so dev/test overrides via
    instance settings work the same way the workspace install flow does.
    """
    try:
        from_settings = get_many_or_instance_settings(
            ["SLACK_APP_CLIENT_ID", "SLACK_APP_CLIENT_SECRET"], CredentialsCaller.INTEGRATIONS
        )
    except CredentialsServiceFailure as exc:
        # The views catch SlackUserOAuthError and redirect back to settings, rather than answering 500.
        raise SlackUserOAuthError("Slack app credentials temporarily unavailable") from exc
    client_id = from_settings["SLACK_APP_CLIENT_ID"]
    client_secret = from_settings["SLACK_APP_CLIENT_SECRET"]
    if not client_id or not client_secret:
        raise SlackUserOAuthError("Slack app credentials not configured")
    return client_id, client_secret


def build_authorize_url(
    *,
    redirect_uri: str,
    state: str,
    slack_team_id: str,
    search_scopes: bool = False,
    mcp_user_scopes: tuple[str, ...] = (),
) -> str:
    """The full Slack OIDC URL the user is redirected to. Only identity
    scopes are requested — bot scopes belong to the separate workspace
    install flow, so the user doesn't see a permissions prompt for things
    the bot already has.

    With ``search_scopes``, the URL asks for user scopes at ``oauth.v2.authorize`` instead, because Sign in with
    Slack cannot grant the search scopes. ``team`` keeps the consent screen on the invite's workspace.
    ``mcp_user_scopes``, the Slack MCP's allowlist, replaces them: the MCP store sends the link's token upstream, so
    the link must hold exactly what the server may read. The work focus needs nothing outside that list.
    """
    client_id, _ = _credentials()
    if search_scopes:
        search_params = {
            "client_id": client_id,
            "user_scope": ",".join(
                dict.fromkeys(mcp_user_scopes or (*SEARCH_USER_SCOPES, *OPTIONAL_SEARCH_USER_SCOPES))
            ),
            "redirect_uri": redirect_uri,
            "state": state,
            "team": slack_team_id,
        }
        return f"{SLACK_OAUTH_V2_AUTHORIZE_URL}?{urlencode(search_params)}"
    params = {
        "client_id": client_id,
        "scope": OIDC_SCOPES,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
    }
    return f"{SLACK_AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(*, code: str, redirect_uri: str, search_scopes: bool = False) -> SlackIdentity:
    """Trade the auth code for a user token at ``openid.connect.token``, then
    call ``openid.connect.userInfo`` to learn who that token belongs to. The
    token is returned on ``SlackIdentity`` so the caller can persist it
    alongside the link.

    ``userInfo`` is used instead of decoding the ``id_token`` JWT — the
    claims are the same, and asking Slack directly over the server-to-server
    channel we just authenticated on avoids carrying JWT-verification code.

    ``redirect_uri`` must match the one used on ``build_authorize_url``
    exactly; Slack rejects the exchange otherwise.
    """
    client_id, client_secret = _credentials()
    if search_scopes:
        return _exchange_user_scopes_code(
            code=code, redirect_uri=redirect_uri, client_id=client_id, client_secret=client_secret
        )
    try:
        token_response = WebClient(source="slack_user_oauth", app_id="posthog").openid_connect_token(
            client_id=client_id,
            client_secret=client_secret,
            code=code,
            redirect_uri=redirect_uri,
        )
    except SlackApiError as exc:
        error = exc.response.get("error") if exc.response else None
        logger.warning("slack_app_user_link_oidc_token_failed", error=error)
        raise SlackUserOAuthError(f"Slack openid.connect.token failed: {error}") from exc
    except (SlackClientError, OSError) as exc:
        raise SlackUserOAuthError("Slack OIDC token request failed") from exc

    user_token = token_response.get("access_token")
    if not user_token:
        raise SlackUserOAuthError("Slack OIDC token response missing access_token")

    try:
        userinfo = WebClient(token=user_token, source="slack_user_oauth", app_id="posthog").openid_connect_userInfo()
    except SlackApiError as exc:
        error = exc.response.get("error") if exc.response else None
        logger.warning("slack_app_user_link_oidc_userinfo_failed", error=error)
        raise SlackUserOAuthError(f"Slack openid.connect.userInfo failed: {error}") from exc
    except (SlackClientError, OSError) as exc:
        raise SlackUserOAuthError("Slack OIDC userInfo request failed") from exc

    # Slack namespaces its non-standard OIDC claims under the
    # `https://slack.com/` prefix; `email` and `name` follow the standard
    # claim names and are only present when their scopes were granted.
    slack_user_id = userinfo.get("https://slack.com/user_id")
    slack_team_id = userinfo.get("https://slack.com/team_id")
    if not slack_user_id or not slack_team_id:
        raise SlackUserOAuthError("Slack userInfo response missing user or team id")

    return SlackIdentity(
        slack_user_id=slack_user_id,
        slack_team_id=slack_team_id,
        slack_team_name=userinfo.get("https://slack.com/team_name"),
        slack_email=userinfo.get("email"),
        user_access_token=user_token,
        # `refresh_token` is only present when the Slack app has
        # `token_rotation_enabled`; falls back to None in today's manifest.
        user_refresh_token=token_response.get("refresh_token"),
        user_scopes=token_response.get("scope") or "",
    )


def _exchange_user_scopes_code(*, code: str, redirect_uri: str, client_id: str, client_secret: str) -> SlackIdentity:
    try:
        response = WebClient(source="slack_user_oauth", app_id="posthog").oauth_v2_access(
            client_id=client_id,
            client_secret=client_secret,
            code=code,
            redirect_uri=redirect_uri,
        )
    except SlackApiError as exc:
        error = exc.response.get("error") if exc.response else None
        logger.warning("slack_app_user_link_oauth_v2_access_failed", error=error)
        raise SlackUserOAuthError(f"Slack oauth.v2.access failed: {error}") from exc
    except (SlackClientError, OSError) as exc:
        raise SlackUserOAuthError("Slack oauth.v2.access request failed") from exc

    authed_user = response.get("authed_user") or {}
    team = response.get("team") or {}
    user_token = authed_user.get("access_token")
    slack_user_id = authed_user.get("id")
    slack_team_id = team.get("id")
    if not user_token or not slack_user_id or not slack_team_id:
        raise SlackUserOAuthError("Slack oauth.v2.access response missing the user, the team or the user token")

    slack_email = None
    try:
        user_info = WebClient(token=user_token, source="slack_user_oauth", app_id="posthog").users_info(
            user=slack_user_id
        )
        slack_email = ((user_info.get("user") or {}).get("profile") or {}).get("email")
    except (SlackApiError, SlackClientError, OSError):
        # The email is only a support detail on the link, so the link goes ahead without it.
        logger.warning("slack_app_user_link_email_lookup_failed", exc_info=True)

    return SlackIdentity(
        slack_user_id=slack_user_id,
        slack_team_id=slack_team_id,
        slack_team_name=team.get("name"),
        slack_email=slack_email,
        user_access_token=user_token,
        user_refresh_token=authed_user.get("refresh_token"),
        # oauth.v2 lists scopes with commas. The OIDC link stores them with spaces, so one parser reads both.
        user_scopes=" ".join(scope for scope in str(authed_user.get("scope") or "").split(",") if scope),
    )


# ---------------------------------------------------------------------------
# Slack-side invite message
# ---------------------------------------------------------------------------


def post_link_invite_message(
    *,
    slack_client: WebClient,
    channel: str,
    slack_user_id: str,
    thread_ts: str | None,
    slack_email: str | None,
    invite_url: str,
) -> None:
    """Post an ephemeral Block Kit message inviting the user to link their
    PostHog account. Visible only to ``slack_user_id``.

    The wording is intentionally minimal — a separate public thread reply
    already diagnoses the matching failure for the rest of the channel, and
    this message's only job is to surface the one-click recovery affordance
    to the affected user. Repeating the diagnosis here would just clutter
    their view.

    Slack's ``url``-bearing buttons require no interactivity handler — clicks
    open the link in the user's browser and the OAuth dance proceeds without
    another round-trip to PostHog. Failures here are logged and swallowed:
    the public text reply has already informed the channel about the
    matching failure, so a button-post failure must not double-up a second
    visible error.
    """
    # `slack_email` is intentionally not interpolated into the body — the
    # public thread reply already names the address PostHog tried to match.
    del slack_email
    fallback_text = "Link your PostHog account to fix this for future mentions."
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"👉 {fallback_text}",
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Link my PostHog account"},
                    "style": "primary",
                    "url": invite_url,
                }
            ],
        },
    ]
    try:
        slack_client.chat_postEphemeral(
            channel=channel,
            user=slack_user_id,
            thread_ts=thread_ts,
            text=fallback_text,
            blocks=blocks,
        )
    except Exception:
        logger.warning(
            "slack_app_user_link_invite_post_failed",
            channel=channel,
            slack_user_id=slack_user_id,
            exc_info=True,
        )
