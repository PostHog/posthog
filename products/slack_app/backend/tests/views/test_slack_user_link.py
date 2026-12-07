"""Tests for ``products.slack_app.backend.views.slack_user_link``.

Covers the two backend views in the user-link OAuth ceremony: the authorize
entrypoint (``GET /complete/slack-link/start/``) and the OAuth callback
(``GET /complete/slack-link/``). Shared fixtures (``org_team_user``,
``workspace_integration``, ``link_user``) come from ``conftest.py`` two
levels up.
"""

from contextlib import nullcontext
from urllib.parse import parse_qs, urlparse

import pytest
from unittest.mock import MagicMock, patch

from django.test import Client, override_settings

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User
from posthog.models.user_integration import UserIntegration

from products.access_control.backend.models.access_control import AccessControl
from products.slack_app.backend.services.slack_user_oauth import (
    INVITE_TOKEN_MAX_AGE_SECONDS,
    CallbackState,
    InviteToken,
    SlackIdentity,
    SlackUserOAuthError,
)
from products.slack_app.backend.tests.conftest import SLACK_TEAM_ID, SLACK_USER_ACCESS_TOKEN, SLACK_USER_ID
from products.slack_app.backend.tests.helpers import encoded_minutes_ago


@pytest.fixture
def captured_link_failures():
    # A failure that names no workspace goes out through the global client, one that does through the Slack app
    # capture, so read both clients.
    with (
        patch("posthog.event_usage.posthoganalytics.capture") as user_capture,
        patch("products.slack_app.backend.analytics.ph_background_capture") as slack_capture,
    ):
        yield lambda: [
            call.kwargs
            for call in [*user_capture.call_args_list, *slack_capture.return_value.call_args_list]
            if call.kwargs.get("event") == "slack app user link failed"
        ]


class TestAuthorizeView:
    @pytest.fixture
    def logged_in_client(self, org_team_user):
        _, _, user = org_team_user
        client = Client()
        client.force_login(user)
        return client, user

    # All failure paths in the authorize view round-trip the user back to
    # Personal integrations with a `slack_link_error=<reason>` query param —
    # mirrors `personal_finish.github_link_complete`. The frontend toast
    # handler in `personalIntegrationsLogic.afterMount` renders the toast.

    def _assert_settings_redirect_error(self, response, expected_reason: str) -> None:
        assert response.status_code == 302
        assert response["Location"].startswith("/settings/user-personal-integrations?")
        assert f"slack_link_error={expected_reason}" in response["Location"]

    @pytest.mark.parametrize(
        "make_state, reason, cause",
        [
            pytest.param(lambda _team_id: "", "invalid_invite", "missing", id="missing"),
            pytest.param(lambda _team_id: "garbage", "invalid_invite", "bad_signature", id="bad_signature"),
            pytest.param(
                lambda team_id: encoded_minutes_ago(
                    InviteToken(slack_team_id=SLACK_TEAM_ID, posthog_team_id=team_id),
                    INVITE_TOKEN_MAX_AGE_SECONDS // 60 + 1,
                ),
                "invite_expired",
                "expired",
                id="expired",
            ),
        ],
    )
    def test_undecodable_invite_redirects_and_reports_why(
        self, logged_in_client, workspace_integration, captured_link_failures, make_state, reason, cause
    ):
        client, user = logged_in_client
        response = client.get(f"/complete/slack-link/start/?state={make_state(workspace_integration.team_id)}")

        self._assert_settings_redirect_error(response, reason)
        [failure] = captured_link_failures()
        assert failure["distinct_id"] == user.distinct_id
        assert failure["properties"]["reason"] == reason
        assert failure["properties"]["cause"] == cause
        assert failure["properties"].get("slack_team_id") == (SLACK_TEAM_ID if cause == "expired" else None)

    def test_unknown_workspace_redirects_with_workspace_not_found(self, logged_in_client, org_team_user):
        client, _ = logged_in_client
        token = InviteToken(
            slack_user_id=SLACK_USER_ID,
            slack_team_id="T-DOES-NOT-EXIST",
            posthog_team_id=999_999,
        ).encode()
        response = client.get(f"/complete/slack-link/start/?state={token}")
        self._assert_settings_redirect_error(response, "workspace_not_found")

    def test_flag_off_redirects_with_flag_off_error(self, logged_in_client, workspace_integration):
        client, _ = logged_in_client
        token = InviteToken(
            slack_user_id=SLACK_USER_ID,
            slack_team_id=SLACK_TEAM_ID,
            posthog_team_id=workspace_integration.team_id,
        ).encode()
        with patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=False):
            response = client.get(f"/complete/slack-link/start/?state={token}")
        self._assert_settings_redirect_error(response, "flag_off")

    @pytest.mark.parametrize("slack_mcp", [True, False])
    def test_the_link_asks_for_user_scopes_on_the_invite_workspace(
        self, slack_mcp: bool, logged_in_client, workspace_integration
    ):
        client, _ = logged_in_client
        token = InviteToken(
            slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, posthog_team_id=workspace_integration.team_id
        ).encode()
        with (
            patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=True),
            # The team has the Slack MCP available, or not.
            patch(
                "products.slack_app.backend.views.slack_user_link.slack_mcp_user_scopes",
                return_value=("channels:history", "search:read.public") if slack_mcp else (),
            ),
            override_settings(SLACK_APP_CLIENT_ID="cid", SLACK_APP_CLIENT_SECRET="csecret"),
        ):
            response = client.get(f"/complete/slack-link/start/?state={token}")

        location = urlparse(response["Location"])
        params = parse_qs(location.query)
        assert f"{location.scheme}://{location.netloc}{location.path}" == "https://slack.com/oauth/v2/authorize"
        assert params["team"] == [SLACK_TEAM_ID]
        user_scopes = params["user_scope"][0].split(",")
        if slack_mcp:
            # The Slack MCP's allowlist is the whole request: the MCP store sends this token upstream, so the link
            # holds exactly what the server may read, and no optional private search.
            assert set(user_scopes) == {"channels:history", "search:read.public"}
        else:
            assert {"search:read.public", "search:read.im", "users:read.email"} <= set(user_scopes)
        assert len(user_scopes) == len(set(user_scopes))
        state = CallbackState.decode(params["state"][0])
        assert isinstance(state, CallbackState) and state.search_scopes is True

    @pytest.mark.parametrize("membership", ["member", "not_member", "lookup_fails"])
    def test_signing_in_reports_whether_the_link_can_succeed(
        self, membership: str, logged_in_client, workspace_integration
    ):
        client, user = logged_in_client
        if membership == "not_member":
            OrganizationMembership.objects.filter(user=user).delete()
        token = InviteToken(
            slack_user_id=SLACK_USER_ID, slack_team_id=SLACK_TEAM_ID, posthog_team_id=workspace_integration.team_id
        ).encode()
        with (
            patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=True),
            patch("products.slack_app.backend.analytics.ph_background_capture") as slack_capture,
            patch(
                "products.slack_app.backend.views.slack_user_link._is_org_member",
                side_effect=RuntimeError("database unavailable"),
            )
            if membership == "lookup_fails"
            else nullcontext(),
            override_settings(SLACK_APP_CLIENT_ID="cid", SLACK_APP_CLIENT_SECRET="csecret"),
        ):
            response = client.get(f"/complete/slack-link/start/?state={token}")

        # The event is analytics only, so a failed lookup still sends the person on to Slack.
        assert response["Location"].startswith("https://slack.com/oauth/v2/authorize")
        [signed_in] = [
            call.kwargs
            for call in slack_capture.return_value.call_args_list
            if call.kwargs.get("event") == "slack app user link signed in"
        ]
        # Keyed like the Link account click, and without the browser user's profile, because Slack has not yet
        # confirmed that the browser user is this Slack user.
        assert signed_in["distinct_id"] == f"slack:{SLACK_TEAM_ID}:{SLACK_USER_ID}"
        assert "$set" not in signed_in["properties"]
        assert signed_in["properties"]["slack_user_id"] == SLACK_USER_ID
        assert (
            signed_in["properties"]["in_workspace_org"]
            == {
                "member": True,
                "not_member": False,
                "lookup_fails": None,
            }[membership]
        )
        assert signed_in["properties"]["account_age_minutes"] < 5

    def test_unauthenticated_user_is_bounced_through_login(self, db):
        # `db` fixture: PostHog's `login_required` consults `User.objects.exists()`
        # before deciding what to do for anonymous traffic, so an empty test DB
        # is the minimum requirement even though this case never touches the
        # view body.
        client = Client()
        response = client.get("/complete/slack-link/start/?state=anything")
        assert response.status_code in (302, 303)


class TestCallbackView:
    @pytest.fixture
    def logged_in_client(self, org_team_user):
        _, _, user = org_team_user
        client = Client()
        client.force_login(user)
        return client, user

    def _state_for(
        self, user, posthog_team_id, *, slack_team_id=SLACK_TEAM_ID, slack_user_id=SLACK_USER_ID, search_scopes=False
    ):
        return CallbackState(
            search_scopes=search_scopes,
            slack_user_id=slack_user_id,
            slack_team_id=slack_team_id,
            posthog_team_id=posthog_team_id,
            posthog_user_id=user.id,
            channel="C001",
            thread_ts="1.2",
        ).encode()

    def _identity(self, **overrides) -> SlackIdentity:
        defaults: dict = {
            "slack_user_id": SLACK_USER_ID,
            "slack_team_id": SLACK_TEAM_ID,
            "slack_team_name": "My Workspace",
            "slack_email": "dev@slack.example",
            "user_access_token": SLACK_USER_ACCESS_TOKEN,
        }
        defaults.update(overrides)
        return SlackIdentity(**defaults)

    # All callback paths — success and error — round-trip to Personal
    # integrations with `slack_link_success=1` or `slack_link_error=<reason>`
    # so the frontend toast handler surfaces the result next to the linked
    # row that just appeared (or didn't).

    def _assert_settings_redirect_error(self, response, expected_reason: str) -> None:
        assert response.status_code == 302
        assert response["Location"].startswith("/settings/user-personal-integrations?")
        assert f"slack_link_error={expected_reason}" in response["Location"]

    def _assert_settings_redirect_success(self, response) -> None:
        assert response.status_code == 302
        assert response["Location"].startswith("/settings/user-personal-integrations?")
        assert "slack_link_success=1" in response["Location"]

    @pytest.mark.parametrize(
        "make_query, reason, cause",
        [
            pytest.param(lambda state: f"state={state}", "missing_code", None, id="missing_code"),
            pytest.param(lambda _state: "code=abc", "invalid_state", "missing", id="missing_state"),
            pytest.param(lambda _state: "code=abc&state=garbage", "invalid_state", "bad_signature", id="bad_state"),
        ],
    )
    def test_incomplete_callback_redirects_and_reports_why(
        self, logged_in_client, workspace_integration, captured_link_failures, make_query, reason, cause
    ):
        client, user = logged_in_client
        state = self._state_for(user, workspace_integration.team_id)

        with patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=True):
            response = client.get(f"/complete/slack-link/?{make_query(state)}")

        self._assert_settings_redirect_error(response, reason)
        [failure] = captured_link_failures()
        assert failure["properties"]["reason"] == reason
        assert failure["properties"].get("cause") == cause
        # Nothing proves the requester started this flow, so the failure must not land on their person.
        assert failure["distinct_id"] != user.distinct_id

    @pytest.mark.parametrize("started_by_requester", [True, False])
    def test_expired_state_redirects_with_state_expired(
        self, logged_in_client, workspace_integration, captured_link_failures, started_by_requester
    ):
        client, user = logged_in_client
        initiator = user if started_by_requester else User.objects.create(email="other@example.com", distinct_id="o-1")
        state = encoded_minutes_ago(
            CallbackState(
                slack_team_id=SLACK_TEAM_ID,
                posthog_team_id=workspace_integration.team_id,
                posthog_user_id=initiator.id,
            ),
            16,
        )

        response = client.get(f"/complete/slack-link/?code=abc&state={state}")

        self._assert_settings_redirect_error(response, "state_expired")
        [failure] = captured_link_failures()
        assert (failure["distinct_id"] == user.distinct_id) is started_by_requester
        assert failure["properties"]["slack_team_id"] == SLACK_TEAM_ID
        assert failure["properties"]["cause"] == "expired"

    @pytest.mark.parametrize(
        "state_from, slack_error, reported_reason",
        [
            pytest.param("requester", "access_denied", "access_denied", id="cancel"),
            pytest.param("requester", "invalid_scope", "slack_oauth_error", id="unknown_error"),
            # The signature covers the state and not the error, so another person's state reports nothing.
            pytest.param("another_user", "access_denied", None, id="another_initiator"),
            pytest.param("undecodable", "access_denied", None, id="undecodable_state"),
        ],
    )
    def test_slack_error_param_is_passed_through(
        self,
        state_from: str,
        slack_error: str,
        reported_reason: str | None,
        logged_in_client,
        workspace_integration,
        captured_link_failures,
    ):
        client, user = logged_in_client
        initiator = (
            User.objects.create(email="other@example.com", distinct_id="o-1") if state_from == "another_user" else user
        )
        state = "x" if state_from == "undecodable" else self._state_for(initiator, workspace_integration.team_id)
        response = client.get(f"/complete/slack-link/?error={slack_error}&state={state}")
        # Slack's error code propagates verbatim so the frontend toast can
        # render the friendly "Slack authorization was canceled." copy.
        self._assert_settings_redirect_error(response, slack_error)
        failures = captured_link_failures()
        if reported_reason is None:
            assert failures == []
        else:
            [failure] = failures
            # Keyed like the Link account click, so a cancel stays in the same person's funnel.
            assert failure["distinct_id"] == f"slack:{SLACK_TEAM_ID}:{SLACK_USER_ID}"
            assert failure["properties"]["reason"] == reported_reason

    @pytest.mark.parametrize(
        "search_scopes, project_access",
        [
            # A link started before every link asked for the search scopes.
            (False, True),
            (True, True),
            # An organization member who cannot reach the invite's project gets the link and no installation in it.
            (True, False),
        ],
    )
    def test_happy_path_creates_link_and_redirects_to_settings(
        self, search_scopes: bool, project_access: bool, logged_in_client, workspace_integration
    ):
        client, user = logged_in_client
        state = self._state_for(user, workspace_integration.team_id, search_scopes=search_scopes)
        if not project_access:
            # A private project: the organization has access control, and the project's default is no access.
            organization = workspace_integration.team.organization
            organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            organization.save()
            AccessControl.objects.create(
                team=workspace_integration.team,
                resource="project",
                resource_id=str(workspace_integration.team_id),
                access_level="none",
            )

        with (
            patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=True),
            patch(
                "products.slack_app.backend.views.slack_user_link.exchange_code",
                return_value=self._identity(user_scopes="search:read.public users:read" if search_scopes else ""),
            ) as exchange,
            patch("products.slack_app.backend.views.slack_user_link.start_work_focus") as work_focus,
            patch(
                "products.slack_app.backend.views.slack_user_link.connect_slack_mcp_from_slack_link",
                return_value=True,
            ) as connect_slack_mcp,
            patch("posthog.models.integration.slack.WebClient"),
            patch("products.slack_app.backend.analytics.ph_background_capture") as mock_ph,
            patch("products.slack_app.backend.views.slack_user_link.request_onboarding") as mock_refresh_card,
        ):
            calls = MagicMock()
            calls.attach_mock(connect_slack_mcp, "connect_slack_mcp")
            calls.attach_mock(work_focus, "start_work_focus")
            response = client.get(f"/complete/slack-link/?code=abc&state={state}")

        self._assert_settings_redirect_success(response)
        assert exchange.call_args.kwargs["search_scopes"] is search_scopes
        assert [call[0] for call in calls.mock_calls][-1] == "start_work_focus"
        assert connect_slack_mcp.called is (search_scopes and project_access)
        assert mock_refresh_card.call_args.args[1] == SLACK_USER_ID
        mock_ph.return_value.alias.assert_called_once_with(
            previous_id=user.distinct_id, distinct_id=f"slack:{SLACK_TEAM_ID}:{SLACK_USER_ID}"
        )
        link = UserIntegration.objects.get(user=user, kind=UserIntegration.IntegrationKind.SLACK)
        assert link.integration_id == SLACK_USER_ID
        if connect_slack_mcp.called:
            assert connect_slack_mcp.call_args.kwargs["slack_link_id"] == str(link.id)
        assert link.config["slack_team_id"] == SLACK_TEAM_ID
        assert link.config["slack_team_name"] == "My Workspace"
        assert link.config["slack_email_at_link"] == "dev@slack.example"
        # The user access token IS persisted (mirrors the GitHub personal flow).
        assert link.sensitive_config == {"user_access_token": SLACK_USER_ACCESS_TOKEN}

    def test_team_mismatch_refuses_to_link(self, logged_in_client, workspace_integration):
        client, user = logged_in_client
        state = self._state_for(user, workspace_integration.team_id)

        with (
            patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=True),
            patch(
                "products.slack_app.backend.views.slack_user_link.exchange_code",
                return_value=self._identity(slack_team_id="T-DIFFERENT", slack_team_name=None, slack_email=None),
            ),
        ):
            response = client.get(f"/complete/slack-link/?code=abc&state={state}")

        self._assert_settings_redirect_error(response, "team_mismatch")
        # No row should have been written.
        assert not UserIntegration.objects.filter(user=user, kind=UserIntegration.IntegrationKind.SLACK).exists()

    def test_oauth_exchange_failure_redirects_with_exchange_failed(self, logged_in_client, workspace_integration):
        client, user = logged_in_client
        state = self._state_for(user, workspace_integration.team_id)

        with (
            patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=True),
            patch(
                "products.slack_app.backend.views.slack_user_link.exchange_code",
                side_effect=SlackUserOAuthError("invalid_code"),
            ),
        ):
            response = client.get(f"/complete/slack-link/?code=abc&state={state}")

        self._assert_settings_redirect_error(response, "exchange_failed")
        assert not UserIntegration.objects.filter(user=user).exists()

    def test_session_mismatch_refuses_to_link(self, org_team_user, workspace_integration):
        # CSRF guard: the attacker starts the OAuth dance themselves so
        # `state.posthog_user_id` points at the attacker, but the callback
        # fires in a *different* PostHog user's browser session (the victim,
        # who clicked a forwarded URL). The link MUST NOT be written against
        # the victim's account. Without this check, the attacker's Slack id
        # would be bound to the victim and every future @mention from the
        # attacker would route to them.
        _, _, victim = org_team_user
        attacker = User.objects.create(email="attacker@example.com", distinct_id="attacker-1")
        client = Client()
        client.force_login(victim)
        # State carries the *attacker's* posthog_user_id (the flow's initiator),
        # but the callback is hitting the victim's session.
        state = self._state_for(attacker, workspace_integration.team_id)

        with (
            patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=True),
            patch("products.slack_app.backend.views.slack_user_link.exchange_code", return_value=self._identity()),
        ):
            response = client.get(f"/complete/slack-link/?code=abc&state={state}")

        self._assert_settings_redirect_error(response, "session_mismatch")
        # No row written against either user.
        assert not UserIntegration.objects.filter(kind=UserIntegration.IntegrationKind.SLACK).exists()

    def test_org_mismatch_refuses_to_link(self, workspace_integration, db):
        # A user logged into PostHog but NOT a member of the workspace's org —
        # e.g. someone who got hold of a forwarded invite URL. The OAuth dance
        # itself can complete (they have a valid session, Slack auth works),
        # but we refuse the write so orphan rows can't accumulate.
        outsider = User.objects.create(email="outsider@example.com", distinct_id="outsider-1")
        client = Client()
        client.force_login(outsider)
        state = self._state_for(outsider, workspace_integration.team_id)
        slack_posts: list[dict] = []
        slack_client = MagicMock(chat_postMessage=MagicMock(side_effect=lambda **sent: slack_posts.append(sent)))

        with (
            patch("products.slack_app.backend.views.slack_user_link.is_slack_app_oauth_enabled", return_value=True),
            patch("products.slack_app.backend.views.slack_user_link.exchange_code", return_value=self._identity()),
            patch("products.slack_app.backend.views.slack_user_link.capture_slack_event") as mock_capture,
            patch("posthog.models.integration.slack.WebClient", return_value=slack_client),
        ):
            response = client.get(f"/complete/slack-link/?code=abc&state={state}")

        self._assert_settings_redirect_error(response, "org_mismatch")
        assert not UserIntegration.objects.filter(user=outsider).exists()
        # The browser only shows an error, so Slack tells the person how to get an invite.
        [posted] = slack_posts
        assert posted["channel"] == SLACK_USER_ID
        assert "outsider@example.com" in posted["text"]
        action_ids = [element["action_id"] for element in posted["blocks"][1]["elements"]]
        assert action_ids == ["slack_onboarding:invite_request", "slack_onboarding:link_again"]
        # The session check has passed here, so the failure keys to the same distinct id
        # a later success would use; otherwise one person's linking funnel splits in two.
        mock_capture.assert_called_once()
        assert mock_capture.call_args.kwargs["posthog_user"] == outsider
