"""Tests for ``products.slack_app.backend.services.slack_user_oauth``.

Covers the linked-user resolver, the Pydantic state models that flow through
Slack's OAuth redirects, and the ``resolve_slack_user`` integration in
``products.slack_app.backend.api`` that consumes them. Shared fixtures
(``org_team_user``, ``workspace_integration``, ``link_user``) come from
``conftest.py`` one level up.
"""

from uuid import uuid4

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

from slack_sdk.errors import SlackApiError

from posthog.credentials_service.errors import CredentialsServiceUnreachableError
from posthog.models.integration import SlackIntegration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.user import User
from posthog.models.user_integration import UserIntegration

from products.slack_app.backend.api import resolve_slack_user
from products.slack_app.backend.services.slack_user_oauth import (
    INVITE_TOKEN_MAX_AGE_SECONDS,
    CallbackState,
    InviteToken,
    SignedStateFailure,
    SlackUserOAuthError,
    build_invite_url,
    exchange_code,
    find_linked_posthog_user,
)
from products.slack_app.backend.tests.conftest import SLACK_TEAM_ID, SLACK_USER_ID
from products.slack_app.backend.tests.helpers import encoded_minutes_ago


class TestFindLinkedPosthogUser:
    def test_returns_linked_user_when_scoped_org_matches(self, org_team_user, link_user):
        org, _, user = org_team_user
        link_user(user, slack_team_name="Test Workspace", slack_email_at_link="dev@example.com")
        found = find_linked_posthog_user(
            slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, candidate_org_ids={org.id}
        )
        assert found is not None
        assert found.id == user.id

    def test_returns_none_when_team_id_does_not_match(self, org_team_user, link_user):
        org, _, user = org_team_user
        link_user(user)
        assert (
            find_linked_posthog_user(slack_user_id=SLACK_USER_ID, slack_team_id="T-OTHER", candidate_org_ids={org.id})
            is None
        )

    def test_returns_none_when_user_is_in_different_org(self, org_team_user, link_user):
        _, _, user = org_team_user
        link_user(user)
        other_org = Organization.objects.create(name="Unrelated")
        assert (
            find_linked_posthog_user(
                slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, candidate_org_ids={other_org.id}
            )
            is None
        )

    def test_returns_none_when_no_link_exists(self, org_team_user):
        org, _, _ = org_team_user
        assert (
            find_linked_posthog_user(
                slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, candidate_org_ids={org.id}
            )
            is None
        )

    def test_empty_inputs_return_none(self):
        # Use a sentinel UUID for the non-empty-set arg since the function
        # signature is `set[UUID]`; the value is never looked up because the
        # early-return guards on empty slack_user_id / slack_team_id fire first.
        sentinel_org_id = uuid4()
        assert (
            find_linked_posthog_user(slack_user_id="", slack_team_id=SLACK_TEAM_ID, candidate_org_ids={sentinel_org_id})
            is None
        )
        assert (
            find_linked_posthog_user(slack_user_id=SLACK_USER_ID, slack_team_id="", candidate_org_ids={sentinel_org_id})
            is None
        )
        assert (
            find_linked_posthog_user(slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, candidate_org_ids=set())
            is None
        )

    def test_multiple_linked_users_returns_most_recent_accessible(self, org_team_user, link_user):
        org, _, first_user = org_team_user
        # Two PostHog accounts in the same org, both linked to the same Slack identity.
        # The DB allows this; the resolver tiebreaks deterministically on
        # `-created_at` (most recently linked wins).
        second_user = User.objects.create(email="dev2@example.com", distinct_id="user-2")
        OrganizationMembership.objects.create(user=second_user, organization=org)
        link_user(first_user)
        link_user(second_user)

        found = find_linked_posthog_user(
            slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, candidate_org_ids={org.id}
        )
        assert found is not None
        assert found.id == second_user.id

    def test_most_recent_link_skipped_when_user_lacks_org_membership(self, org_team_user, link_user):
        org, _, first_user = org_team_user
        # `first_user` is in `org`; `second_user` is in `unrelated_org`. With
        # candidate_org_ids={org.id}, only `first_user` qualifies even though
        # `second_user` linked more recently. Resolver must walk past the
        # most-recent link rather than refusing to match.
        unrelated_org = Organization.objects.create(name="Unrelated")
        second_user = User.objects.create(email="dev2@example.com", distinct_id="user-2")
        OrganizationMembership.objects.create(user=second_user, organization=unrelated_org)
        link_user(first_user)
        link_user(second_user)

        found = find_linked_posthog_user(
            slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, candidate_org_ids={org.id}
        )
        assert found is not None
        assert found.id == first_user.id

    def test_most_recent_link_skipped_when_that_user_is_deactivated(self, org_team_user, link_user):
        org, _, first_user = org_team_user
        # Both accounts are in `org`, so only `is_active` separates them.
        second_user = User.objects.create(email="dev2@example.com", distinct_id="user-2", is_active=False)
        OrganizationMembership.objects.create(user=second_user, organization=org)
        link_user(first_user)
        link_user(second_user)

        found = find_linked_posthog_user(
            slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, candidate_org_ids={org.id}
        )
        assert found is not None
        assert found.id == first_user.id

    def test_returns_none_when_the_only_linked_user_is_deactivated(self, org_team_user, link_user):
        org, _, user = org_team_user
        link_user(user)
        user.is_active = False
        user.save(update_fields=["is_active"])

        assert (
            find_linked_posthog_user(
                slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, candidate_org_ids={org.id}
            )
            is None
        )


class TestUserSlackIntegrationFromIdentity:
    """Tests for the model factory that the OAuth callback hands off to.

    Lives with the service tests because the factory is tightly coupled to
    the OAuth-flow output shape (``SlackIdentity`` fields → ``UserIntegration``
    row), even though the function itself is defined under ``posthog.models``.
    """

    def test_creates_row_with_stored_user_token(self, org_team_user, link_user):
        _, _, user = org_team_user
        integration = link_user(
            user,
            slack_team_name="Workspace",
            slack_email_at_link="dev@slack.example",
            user_access_token="xoxp-fresh",
        )
        assert integration.kind == UserIntegration.IntegrationKind.SLACK
        assert integration.integration_id == SLACK_USER_ID
        assert integration.config["slack_team_id"] == SLACK_TEAM_ID
        assert integration.config["slack_team_name"] == "Workspace"
        assert integration.config["slack_email_at_link"] == "dev@slack.example"
        # Token persisted in symmetry with the GitHub personal flow — future
        # "act as user" scopes can reuse it without a fresh OAuth consent.
        assert integration.sensitive_config == {"user_access_token": "xoxp-fresh"}

    def test_update_refreshes_token_in_place(self, org_team_user, link_user):
        _, _, user = org_team_user
        first = link_user(user, slack_team_name="Old name", user_access_token="xoxp-1")
        second = link_user(
            user,
            slack_team_name="New name",
            slack_email_at_link="dev@slack.example",
            user_access_token="xoxp-2",
        )
        assert first.id == second.id
        assert second.config["slack_team_name"] == "New name"
        assert second.sensitive_config == {"user_access_token": "xoxp-2"}


class TestResolveSlackUserWithLink:
    """Integration of ``api.resolve_slack_user`` with the linked-user lookup.

    Lives here rather than in ``tests/test_resolve_slack_user.py`` because the
    behavior under test is owned by the user-link service — the resolver just
    delegates the lookup to it.
    """

    @patch("posthog.models.integration.slack.WebClient")
    @patch("products.slack_app.backend.api.is_slack_app_oauth_enabled")
    def test_flag_off_falls_through_to_email_path_unchanged(
        self, mock_flag, mock_webclient_class, org_team_user, workspace_integration, link_user
    ):
        _, _, user = org_team_user
        # Even with a link row present, flag-off behavior must not consult it.
        link_user(user)
        mock_flag.return_value = False
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client
        mock_client.users_info.return_value = {"user": {"profile": {"email": "dev@example.com"}}}

        result = resolve_slack_user(
            SlackIntegration(workspace_integration), workspace_integration, SLACK_USER_ID, "C001", "1234.5"
        )

        assert result is not None
        # users.info IS called — confirms email path ran.
        assert mock_client.users_info.called
        assert result.slack_email == "dev@example.com"

    @patch("posthog.models.integration.slack.WebClient")
    @patch("products.slack_app.backend.api.is_slack_app_oauth_enabled")
    def test_flag_on_with_link_short_circuits_email_lookup(
        self, mock_flag, mock_webclient_class, org_team_user, workspace_integration, link_user
    ):
        _, _, user = org_team_user
        link_user(user)
        mock_flag.return_value = True
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        result = resolve_slack_user(
            SlackIntegration(workspace_integration), workspace_integration, SLACK_USER_ID, "C001", "1234.5"
        )

        assert result is not None
        assert result.user.id == user.id
        # The whole point: no Slack API hit when a link exists.
        mock_client.users_info.assert_not_called()
        # And the contract: slack_email is None on the linked path.
        assert result.slack_email is None

    # `test_flag_on_with_link_but_no_team_access_returns_none` lives at
    # `tests/test_zz_resolve_slack_user_with_link_no_access.py` — see that
    # file's module docstring for why it can't live next to its siblings here.

    @patch("posthog.models.integration.slack.WebClient")
    @patch("products.slack_app.backend.api.post_link_invite_message")
    @patch("products.slack_app.backend.api.is_slack_app_oauth_enabled")
    def test_flag_on_with_no_link_and_no_membership_posts_invite(
        self,
        mock_flag,
        mock_post_invite,
        mock_webclient_class,
        org_team_user,
        workspace_integration,
    ):
        mock_flag.return_value = True
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client
        mock_client.users_info.return_value = {"user": {"profile": {"email": "stranger@example.com"}}}

        with patch("products.slack_app.backend.api.settings") as mock_settings:
            mock_settings.DEBUG = False
            result = resolve_slack_user(
                SlackIntegration(workspace_integration),
                workspace_integration,
                SLACK_USER_ID,
                "C001",
                "1234.5",
            )

        assert result is None
        # Two messages by design: a public thread reply explaining the failure
        # to the rest of the channel, plus an ephemeral button visible only
        # to the affected user. Confirming both fire — neither is redundant
        # because their audiences differ.
        assert mock_client.chat_postMessage.called or mock_client.chat_postEphemeral.called
        mock_post_invite.assert_called_once()
        invite_kwargs = mock_post_invite.call_args.kwargs
        assert invite_kwargs["slack_user_id"] == SLACK_USER_ID
        assert invite_kwargs["slack_email"] == "stranger@example.com"
        assert invite_kwargs["invite_url"].startswith("http")

    @patch("posthog.models.integration.slack.WebClient")
    @patch("products.slack_app.backend.api.post_link_invite_message")
    @patch("products.slack_app.backend.api.is_slack_app_oauth_enabled")
    def test_flag_off_with_no_membership_does_not_post_invite(
        self,
        mock_flag,
        mock_post_invite,
        mock_webclient_class,
        org_team_user,
        workspace_integration,
    ):
        mock_flag.return_value = False
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client
        mock_client.users_info.return_value = {"user": {"profile": {"email": "stranger@example.com"}}}

        with patch("products.slack_app.backend.api.settings") as mock_settings:
            mock_settings.DEBUG = False
            result = resolve_slack_user(
                SlackIntegration(workspace_integration),
                workspace_integration,
                SLACK_USER_ID,
                "C001",
                "1234.5",
            )

        assert result is None
        mock_post_invite.assert_not_called()


class TestExchangeCode:
    OIDC_CLAIMS = {
        "https://slack.com/user_id": SLACK_USER_ID,
        "https://slack.com/team_id": SLACK_TEAM_ID,
        "https://slack.com/team_name": "My Workspace",
        "email": "dev@slack.example",
    }

    @pytest.fixture(autouse=True)
    def credentials(self):
        with (
            override_settings(SLACK_APP_CLIENT_ID="cid", SLACK_APP_CLIENT_SECRET="csecret"),
        ):
            yield

    @pytest.fixture
    def slack_client(self):
        with patch("products.slack_app.backend.services.slack_user_oauth.WebClient") as mock_cls:
            client = mock_cls.return_value
            client.openid_connect_token.return_value = {"access_token": "xoxp-user", "refresh_token": None}
            client.openid_connect_userInfo.return_value = dict(self.OIDC_CLAIMS)
            yield mock_cls

    def test_maps_oidc_claims_to_identity(self, slack_client):
        identity = exchange_code(code="abc", redirect_uri="https://ph.example/complete/slack-link/")

        assert identity.slack_user_id == SLACK_USER_ID
        assert identity.slack_team_id == SLACK_TEAM_ID
        assert identity.slack_team_name == "My Workspace"
        assert identity.slack_email == "dev@slack.example"
        assert identity.user_access_token == "xoxp-user"
        # userInfo must be asked with the token minted by the code exchange —
        # a bot or stale token would report the wrong (or no) identity.
        slack_client.assert_any_call(token="xoxp-user", source="slack_user_oauth", app_id="posthog")

    def test_token_exchange_api_error_wraps_into_oauth_error(self, slack_client):
        slack_client.return_value.openid_connect_token.side_effect = SlackApiError(
            "bad code", {"ok": False, "error": "invalid_code"}
        )
        with pytest.raises(SlackUserOAuthError, match="invalid_code"):
            exchange_code(code="abc", redirect_uri="https://ph.example/complete/slack-link/")

    @pytest.mark.parametrize("missing_claim", ["https://slack.com/user_id", "https://slack.com/team_id"])
    def test_missing_identity_claims_raise_oauth_error(self, slack_client, missing_claim):
        claims = {key: value for key, value in self.OIDC_CLAIMS.items() if key != missing_claim}
        slack_client.return_value.openid_connect_userInfo.return_value = claims
        with pytest.raises(SlackUserOAuthError, match="missing user or team id"):
            exchange_code(code="abc", redirect_uri="https://ph.example/complete/slack-link/")

    def test_credentials_service_failure_raises_oauth_error(self, slack_client):
        with patch(
            "products.slack_app.backend.services.slack_user_oauth.get_many_or_instance_settings",
            side_effect=CredentialsServiceUnreachableError("refused"),
        ):
            with pytest.raises(SlackUserOAuthError, match="temporarily unavailable"):
                exchange_code(code="abc", redirect_uri="https://ph.example/complete/slack-link/")
        slack_client.return_value.openid_connect_token.assert_not_called()

    @pytest.mark.parametrize("email_lookup_works", [True, False])
    def test_user_scopes_exchange_maps_the_authed_user(self, slack_client, email_lookup_works):
        client = slack_client.return_value
        client.oauth_v2_access.return_value = {
            "authed_user": {"id": SLACK_USER_ID, "access_token": "xoxp-user", "scope": "search:read.public,users:read"},
            "team": {"id": SLACK_TEAM_ID, "name": "My Workspace"},
        }
        if email_lookup_works:
            client.users_info.return_value = {"user": {"profile": {"email": "dev@slack.example"}}}
        else:
            client.users_info.side_effect = SlackApiError("no", {"ok": False, "error": "missing_scope"})

        identity = exchange_code(code="abc", redirect_uri="https://ph.example/complete/slack-link/", search_scopes=True)

        assert (identity.slack_user_id, identity.slack_team_id) == (SLACK_USER_ID, SLACK_TEAM_ID)
        assert identity.user_access_token == "xoxp-user"
        assert identity.user_scopes == "search:read.public users:read"
        assert identity.slack_email == ("dev@slack.example" if email_lookup_works else None)
        client.openid_connect_token.assert_not_called()


@pytest.mark.django_db(transaction=False)
class TestInviteToken:
    @pytest.mark.parametrize(
        "minutes_ago", [pytest.param(0, id="fresh"), pytest.param(3 * 24 * 60, id="three_days_old")]
    )
    def test_round_trips(self, minutes_ago):
        original = InviteToken(
            slack_user_id=SLACK_USER_ID,
            slack_team_id=SLACK_TEAM_ID,
            posthog_team_id=42,
            channel="C001",
            thread_ts="1.2",
        )
        decoded = InviteToken.decode(encoded_minutes_ago(original, minutes_ago))
        assert decoded == original

    def test_settings_initiated_invite_omits_slack_user_id(self):
        original = InviteToken(slack_team_id=SLACK_TEAM_ID, posthog_team_id=42)
        decoded = InviteToken.decode(original.encode())
        assert isinstance(decoded, InviteToken)
        assert decoded.slack_user_id is None
        assert decoded.channel is None

    @pytest.mark.parametrize(
        "make_token, expected",
        [
            pytest.param(lambda: "", SignedStateFailure(cause="missing"), id="missing"),
            pytest.param(
                lambda: InviteToken(slack_team_id=SLACK_TEAM_ID, posthog_team_id=42).encode() + "x",
                SignedStateFailure(cause="bad_signature"),
                id="tampered",
            ),
            # A callback state must not satisfy the invite check (cross-salt).
            pytest.param(
                lambda: CallbackState(slack_team_id="T1", posthog_team_id=1, posthog_user_id=99).encode(),
                SignedStateFailure(cause="bad_signature"),
                id="other_salt",
            ),
            pytest.param(
                lambda: encoded_minutes_ago(
                    InviteToken(slack_team_id=SLACK_TEAM_ID, posthog_team_id=42), INVITE_TOKEN_MAX_AGE_SECONDS // 60 + 1
                ),
                SignedStateFailure(cause="expired", slack_team_id=SLACK_TEAM_ID, posthog_team_id=42),
                id="expired",
            ),
        ],
    )
    def test_decode_failure_names_the_cause(self, make_token, expected):
        assert InviteToken.decode(make_token()) == expected

    def test_invite_url_contains_signed_state(self):
        url = build_invite_url(
            slack_user_id=SLACK_USER_ID,
            slack_team_id=SLACK_TEAM_ID,
            posthog_team_id=42,
            channel=None,
            thread_ts=None,
        )
        assert "/complete/slack-link/start/?state=" in url


class TestCallbackState:
    def test_round_trips(self):
        original = CallbackState(slack_team_id="T1", posthog_team_id=1, posthog_user_id=99, slack_user_id="U1")
        decoded = CallbackState.decode(original.encode())
        assert decoded == original

    def test_rejects_invite_token(self):
        # Cross-salt protection in the other direction too.
        invite = InviteToken(slack_team_id="T1", posthog_team_id=1).encode()
        assert CallbackState.decode(invite) == SignedStateFailure(cause="bad_signature")
