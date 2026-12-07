import json
import time
from datetime import timedelta
from typing import Any, cast

from unittest.mock import MagicMock, PropertyMock, patch

from django.core.cache import cache
from django.db import OperationalError
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.client import RequestFactory
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from posthog.models.integration import Integration, SlackIntegration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.slack_app.backend.api import SLACK_MENTION_DROPPED_EVENT, _app_mention_ignore_reason
from products.slack_app.backend.models import SlackSettings, SlackUserProfileCache
from products.slack_app.backend.tests.helpers import sign_slack_request

_EU_ADHOC_INSIGHT_URL = "https://eu.posthog.com/project/2/insights/new#q=%7B%22kind%22%3A%22InsightVizNode%22%7D"


class TestLinkSharedUrlRegion(SimpleTestCase):
    @parameterized.expand(
        [
            ("us_host", ["https://us.posthog.com/project/2/insights/abc"], "US"),
            ("legacy_app_host", ["https://app.posthog.com/i/abc"], "US"),
            ("eu_host", ["https://eu.posthog.com/project/2/insights/abc"], "EU"),
            ("bare_domain_names_no_region", ["https://posthog.com/i/abc"], None),
            (
                "conflicting_regions",
                ["https://us.posthog.com/i/abc", "https://eu.posthog.com/i/def"],
                None,
            ),
            # A replay link can never unfurl, so it must not speak for the event's region either.
            (
                "unfurlable_links_only",
                ["https://eu.posthog.com/project/2/replay/abc", "https://us.posthog.com/i/abc"],
                "US",
            ),
            ("adhoc_insight_alone", [_EU_ADHOC_INSIGHT_URL], "EU"),
            # Beside another link the handler drops an ad hoc link, so it must not route the event.
            ("adhoc_insight_beside_a_saved_link", [_EU_ADHOC_INSIGHT_URL, "https://us.posthog.com/i/abc"], "US"),
        ]
    )
    def test_region_from_link_hosts(self, _name: str, urls: list[str], expected: str | None) -> None:
        from products.slack_app.backend.api import _link_shared_url_region

        event = {"type": "link_shared", "links": [{"url": url} for url in urls]}
        assert _link_shared_url_region(event) == expected


class TestAppMentionIgnoreReason(SimpleTestCase):
    @parameterized.expand(
        [
            ("package_path_only", "<@U0BOT>/react-native-plugin", "path_mention"),
            ("repo_path_mid_sentence", "have a look at <@U0BOT>/posthog-js", "path_mention"),
            # A glued path alongside a real tag means somebody is addressing the app for real,
            # and we can't tell which of the two mentions is ours without a users.info call.
            ("path_plus_tagged_mention", "<@U0BOT>/posthog-js is broken <@U0BOT> fix it", None),
            ("plain_mention", "<@U0BOT> fix the login redirect", None),
            ("no_mention", "fix the login redirect", None),
        ]
    )
    def test_mentions_glued_to_a_path_are_ignored(self, _name: str, text: str, expected: str | None) -> None:
        event = {"type": "app_mention", "channel": "C001", "user": "U123", "ts": "1234.5678", "text": text}
        assert _app_mention_ignore_reason(event) == expected


class TestPostHogCodeEventHandler(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.signing_secret = "posthog-code-test-secret"

    def _post_event(self, payload: dict, **extra_headers) -> Any:
        return self._post_body(json.dumps(payload).encode(), **extra_headers)

    def _post_body(self, body: bytes, **extra_headers) -> Any:
        signed = sign_slack_request(body, self.signing_secret)
        return self.client.post(
            "/slack/event-callback/",
            data=body,
            content_type="application/json",
            HTTP_X_SLACK_SIGNATURE=signed.signature,
            HTTP_X_SLACK_REQUEST_TIMESTAMP=signed.timestamp,
            **extra_headers,
        )

    def _post_retry(self, payload: dict, retry_num: str, reason: str = "http_error") -> Any:
        return self._post_event(payload, HTTP_X_SLACK_RETRY_NUM=retry_num, HTTP_X_SLACK_RETRY_REASON=reason)

    @staticmethod
    def _mention_payload(event_id: str) -> dict:
        return {
            "type": "event_callback",
            "team_id": "T12345",
            "event_id": event_id,
            "event": {"type": "app_mention", "text": "hi", "channel": "C001", "user": "U123", "ts": "1234.5678"},
        }

    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_url_verification(self, mock_config):
        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        response = self._post_event({"type": "url_verification", "challenge": "test-challenge-123"})
        assert response.status_code == 200
        assert response.json() == {"challenge": "test-challenge-123"}

    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_invalid_signature(self, mock_config):
        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": "different-secret"}
        response = self._post_event({"type": "url_verification", "challenge": "test"})
        assert response.status_code == 403

    @parameterized.expand(
        [
            ("retry_without_a_failed_route_is_dropped", [("1", "handled_locally", 200)]),
            (
                "retry_after_proxy_failed_is_replayed",
                [(None, "proxy_failed", 502), ("1", "handled_locally", 202)],
            ),
            (
                "retry_after_a_replayed_retry_is_dropped",
                [
                    (None, "proxy_failed", 502),
                    ("1", "handled_locally", 202),
                    ("2", "handled_locally", 200),
                ],
            ),
            (
                "replayed_retry_that_fails_again_is_replayed_again",
                [
                    (None, "proxy_failed", 502),
                    ("1", "proxy_failed", 502),
                    ("2", "handled_locally", 202),
                ],
            ),
            (
                "replayed_retry_that_raises_is_replayed_again",
                [
                    (None, "proxy_failed", 502),
                    ("1", RuntimeError("integration lookup failed"), 500),
                    ("2", "handled_locally", 202),
                ],
            ),
        ]
    )
    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("posthoganalytics.capture_exception")
    @patch("products.slack_app.backend.api.route_posthog_code_event_to_relevant_region")
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_retry_is_dropped_unless_this_region_failed_to_route_the_event(
        self,
        _name,
        deliveries: list[tuple[str | None, str | Exception, int]],
        mock_config,
        mock_route,
        _mock_capture_exception,
    ):
        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        self.client.raise_request_exception = False
        payload = self._mention_payload("Ev_RETRY")
        for retry_num, route_result, expected_status in deliveries:
            mock_route.side_effect = route_result if isinstance(route_result, Exception) else None
            mock_route.return_value = route_result
            response = self._post_retry(payload, retry_num) if retry_num else self._post_event(payload)
            assert response.status_code == expected_status, f"retry {retry_num}"

    @parameterized.expand(
        [
            ("during_lookups_then_forward_fails", "lookups", 500, 502, 202),
            ("during_forward_then_forward_fails", "forward", 500, 502, 202),
            ("during_forward_then_forward_succeeds", "forward", 200, 202, 200),
        ]
    )
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    @patch("products.slack_app.backend.api.requests.request")
    @patch("products.slack_app.backend.api.route_posthog_code_event_to_relevant_region")
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_retry_during_the_first_attempt_is_deferred_until_it_has_an_outcome(
        self,
        _name,
        retry_during: str,
        forward_status: int,
        expected_first_status: int,
        expected_later_retry_status: int,
        mock_config,
        mock_route,
        mock_request,
    ):
        from products.slack_app.backend.api import _proxy_event_and_return_route

        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        payload = self._mention_payload("Ev_SLOW")
        retry_statuses_during_first_attempt: list[int] = []

        def send_retry(phase: str) -> None:
            if phase == retry_during and not retry_statuses_during_first_attempt:
                retry = self._post_retry(payload, "1", reason="http_timeout")
                retry_statuses_during_first_attempt.append(retry.status_code)

        def route_with_slow_lookups(request, *_args, **_kwargs):
            send_retry("lookups")
            return _proxy_event_and_return_route(request, "us.posthog.com")

        def slow_forward(**_kwargs):
            send_retry("forward")
            return MagicMock(status_code=forward_status)

        mock_route.side_effect = route_with_slow_lookups
        mock_request.side_effect = slow_forward
        first = self._post_event(payload)
        mock_request.side_effect = None
        mock_request.return_value = MagicMock(status_code=200)
        later_retry = self._post_retry(payload, "2")

        assert (retry_statuses_during_first_attempt, first.status_code, later_retry.status_code) == (
            [503],
            expected_first_status,
            expected_later_retry_status,
        )

    @parameterized.expand(
        [
            ("unreadable_retry_state_drops_a_retry_that_has_a_failed_marker", True, "1", True, 200),
            ("invalid_json_retry_is_dropped", False, "1", False, 200),
            ("invalid_json_first_delivery_is_rejected", False, None, False, 400),
        ]
    )
    @patch("products.slack_app.backend.api.route_posthog_code_event_to_relevant_region", return_value="handled_locally")
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_retry_falls_back_to_dropping_when_its_state_cannot_be_read(
        self,
        _name,
        valid_body: bool,
        retry_num: str | None,
        cache_fails: bool,
        expected_status: int,
        mock_config,
        _mock_route,
    ):
        from products.slack_app.backend import api

        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        api.cache.set(api._event_marker_key("event_route_failed", "Ev_STATE"), True)
        body = json.dumps(self._mention_payload("Ev_STATE")).encode() if valid_body else b"not json"
        retry_headers = (
            {"HTTP_X_SLACK_RETRY_NUM": retry_num, "HTTP_X_SLACK_RETRY_REASON": "http_error"} if retry_num else {}
        )
        unreadable_cache = MagicMock(**{"get.side_effect": ConnectionError, "delete.side_effect": ConnectionError})

        with patch("products.slack_app.backend.api.cache", unreadable_cache if cache_fails else api.cache):
            response = self._post_body(body, **retry_headers)

        assert response.status_code == expected_status

    @patch("products.slack_app.backend.api.route_posthog_code_event_to_relevant_region")
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_retry_is_not_dropped_when_the_first_attempt_fails_between_the_marker_reads(self, mock_config, mock_route):
        from products.slack_app.backend import api

        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        mock_route.return_value = "handled_locally"
        payload = self._mention_payload("Ev_RACE")
        real_cache = api.cache
        real_cache.set(api._event_marker_key("event_in_flight", "Ev_RACE"), True)
        marker_reads: list[str] = []

        def finish_first_attempt_with_a_failed_route() -> None:
            real_cache.set(api._event_marker_key("event_route_failed", "Ev_RACE"), True)
            real_cache.delete(api._event_marker_key("event_in_flight", "Ev_RACE"))

        class FirstAttemptFailsAfterTheFirstMarkerRead:
            def __getattr__(self, name: str) -> Any:
                operation = getattr(real_cache, name)
                if name not in ("get", "delete"):
                    return operation

                def read_then_maybe_finish(key: str, *args: Any, **kwargs: Any) -> Any:
                    result = operation(key, *args, **kwargs)
                    if "Ev_RACE" in key and not marker_reads:
                        marker_reads.append(key)
                        finish_first_attempt_with_a_failed_route()
                    return result

                return read_then_maybe_finish

        with patch("products.slack_app.backend.api.cache", FirstAttemptFailsAfterTheFirstMarkerRead()):
            racing_retry = self._post_retry(payload, "1", reason="http_timeout")
        later_retry = self._post_retry(payload, "2")

        assert (racing_retry.status_code, later_retry.status_code) == (503, 202)

    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    @patch("products.slack_app.backend.api.requests.request")
    @patch("products.slack_app.backend.api.route_posthog_code_event_to_relevant_region")
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_replayed_retry_reaches_the_other_region_without_slack_retry_headers(
        self, mock_config, mock_route, mock_request
    ):
        from products.slack_app.backend.api import REGION_PROXY_HEADER, _proxy_event_and_return_route

        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        mock_route.side_effect = lambda request, *_args, **_kwargs: _proxy_event_and_return_route(
            request, "us.posthog.com"
        )
        mock_request.side_effect = [MagicMock(status_code=500), MagicMock(status_code=200)]
        payload = self._mention_payload("Ev_FORWARD")

        first = self._post_event(payload)
        retry = self._post_retry(payload, "1")

        assert (first.status_code, retry.status_code) == (502, 202)
        forwarded_headers = {key.lower(): value for key, value in mock_request.call_args.kwargs["headers"].items()}
        assert "x-slack-retry-num" not in forwarded_headers
        assert "x-slack-retry-reason" not in forwarded_headers
        assert forwarded_headers[REGION_PROXY_HEADER.lower()] == "1"

    def test_method_not_allowed(self):
        response = self.client.get("/slack/event-callback/")
        assert response.status_code == 405

    @parameterized.expand(
        [
            ("app_mention_handled_locally", "app_mention", "handled_locally", 202, True),
            ("app_mention_proxy_failed", "app_mention", "proxy_failed", 502, True),
            ("app_mention_no_integration", "app_mention", "no_integration", 202, True),
            ("member_joined_channel_routes", "member_joined_channel", "handled_locally", 202, True),
            ("message_dm_routes", "message", "handled_locally", 202, True),
            ("app_uninstalled_routes", "app_uninstalled", "handled_locally", 202, True),
            ("reaction_added_routes", "reaction_added", "handled_locally", 202, True),
            ("non_handled_event_type_skips_routing", "emoji_changed", "handled_locally", 202, False),
        ]
    )
    @patch("products.slack_app.backend.api.route_posthog_code_event_to_relevant_region")
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_event_callback_dispatch(
        self,
        _name,
        event_type: str,
        route_result: str,
        expected_status: int,
        should_route: bool,
        mock_config,
        mock_route,
    ):
        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        mock_route.return_value = route_result
        payload = {
            "type": "event_callback",
            "team_id": "T12345",
            "event": {"type": event_type, "text": "hello", "channel": "C001", "user": "U123", "ts": "1234.5678"},
        }
        response = self._post_event(payload)
        assert response.status_code == expected_status
        if should_route:
            mock_route.assert_called_once()
        else:
            mock_route.assert_not_called()

    @patch(
        "products.slack_app.backend.api.route_posthog_code_event_to_relevant_region", side_effect=RuntimeError("boom")
    )
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_an_exception_while_routing_reaches_error_tracking_with_the_workspace(self, mock_config, _mock_route):
        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        tags_at_capture: list[dict] = []
        self.client.raise_request_exception = False

        with patch(
            "posthoganalytics.capture_exception",
            side_effect=lambda *_args, **_kwargs: tags_at_capture.append(posthoganalytics.get_tags()),
        ):
            response = self._post_event(
                {"type": "event_callback", "team_id": "T12345", "event": {"type": "app_mention", "text": "hi"}}
            )

        assert response.status_code == 500
        assert [tags.get("slack_team_id") for tags in tags_at_capture] == ["T12345"]

    @patch("products.slack_app.backend.api.route_posthog_code_event_to_relevant_region")
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_link_shared_logs_unfurl_context(self, mock_config, mock_route):
        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        mock_route.return_value = "handled_locally"
        payload = {
            "type": "event_callback",
            "team_id": "T12345",
            "event_id": "Ev12345",
            "is_ext_shared_channel": True,
            "event": {
                "type": "link_shared",
                "channel": "C001",
                "message_ts": "1234.5678",
                "user": "U123",
                "links": [
                    {"url": "https://us.posthog.com/project/2/insights/abc123"},
                    {"url": "https://us.posthog.com/project/2/dashboard/456"},
                    {"url": "https://example.com/project/2/insights/not-posthog"},
                ],
            },
        }

        with capture_logs() as logs:
            response = self._post_event(payload)

        assert response.status_code == 202
        unfurl_log = next(log for log in logs if log["event"] == "slack_link_unfurl_received")
        assert unfurl_log == {
            "event": "slack_link_unfurl_received",
            "slack_team_id": "T12345",
            "event_id": "Ev12345",
            "channel": "C001",
            "message_ts": "1234.5678",
            "is_ext_shared_channel": True,
            "is_ext_shared_channel_type": "bool",
            "resources": [{"type": "insight", "ref": "abc123"}, {"type": "dashboard", "ref": "456"}],
            "log_level": "info",
        }


class TestRoutePostHogCodeEventToRelevantRegion(TestCase):
    def setUp(self):
        self.enterContext(patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=False))
        from products.slack_app.backend.services.slack_scopes import REQUIRED_SLACK_SCOPES

        cache.clear()
        self.factory = RequestFactory()
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create(email="dev@example.com", distinct_id="user-1")
        OrganizationMembership.objects.create(organization=self.organization, user=self.user)
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save()
        self.posthog_code_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T12345",
            config={"scope": ",".join(sorted(REQUIRED_SLACK_SCOPES))},
            sensitive_config={"access_token": "xoxb-posthog-code-test"},
        )
        # Seed the Slack-user → email cache so routing can resolve U123 → self.user
        # without calling the Slack API. New tests that exercise the unauthorised
        # paths override this row (or delete it) deliberately.
        self._seed_slack_user_cache("U123", "dev@example.com")
        self.event = {
            "type": "app_mention",
            "channel": "C001",
            "user": "U123",
            "ts": "1234.5678",
            "text": "<@U0BOT> how many signups last week",
        }

    def _seed_slack_user_cache(self, slack_user_id: str, email: str | None) -> SlackUserProfileCache:
        from django.utils import timezone

        return SlackUserProfileCache.objects.create(
            integration=self.posthog_code_integration,
            slack_user_id=slack_user_id,
            email=email,
            display_name="Dev",
            real_name="Dev User",
            refreshed_at=timezone.now(),
        )

    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_local_match_starts_temporal_workflow(self, mock_sync_connect, mock_asyncio_run):
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_sync_connect.assert_called_once()
        mock_sync_connect.return_value.start_workflow.assert_called_once()
        mock_asyncio_run.assert_called_once()

    @parameterized.expand(
        [
            ("fans_out_to_other_region", False, 1),
            ("proxied_does_not_fan_out_again", True, 0),
        ]
    )
    @patch("products.slack_app.backend.api._proxy_event_to_region")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_uninstalled_clears_workspace_profile_cache(
        self, _name, proxied: bool, expected_proxy_calls: int, mock_proxy
    ):
        # An uninstall must clear the workspace's cached Slack profiles (stale emails
        # otherwise break user resolution after a reinstall) while leaving other
        # workspaces' cache rows and the Integration row itself untouched.
        other_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T99999",
            sensitive_config={"access_token": "xoxb-other"},
        )
        SlackUserProfileCache.objects.create(
            integration=other_integration,
            slack_user_id="U999",
            email="other@example.com",
        )

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        headers = {"x-posthog-region-proxied": "1"} if proxied else {}
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com", headers=headers)
        result = route_posthog_code_event_to_relevant_region(request, {"type": "app_uninstalled"}, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        assert not SlackUserProfileCache.objects.filter(integration=self.posthog_code_integration).exists()
        assert SlackUserProfileCache.objects.filter(integration=other_integration).exists()
        assert Integration.objects.filter(id=self.posthog_code_integration.id).exists()
        assert mock_proxy.call_count == expected_proxy_calls

    @patch("products.slack_app.backend.api.capture_slack_event")
    @patch("products.slack_app.backend.api._proxy_event_to_region")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_uninstalled_captures_once_for_multi_project_workspace(self, _mock_proxy, mock_capture):
        # A workspace linked to several projects has several rows here; capturing per
        # row would let one uninstall inflate a plain count of the event.
        second_team = Team.objects.create(organization=self.organization, name="Second Team")
        Integration.objects.create(
            team=second_team,
            kind="slack",
            integration_id="T12345",
            sensitive_config={"access_token": "xoxb-second"},
        )
        Integration.objects.filter(id=self.posthog_code_integration.id).update(
            created_at=timezone.now() - timedelta(days=40, hours=1)
        )

        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        route_posthog_code_event_to_relevant_region(request, {"type": "app_uninstalled"}, "T12345")

        mock_capture.assert_called_once()
        assert mock_capture.call_args.args[1] == "slack app uninstalled"
        assert mock_capture.call_args.kwargs["linked_project_count"] == 2
        assert mock_capture.call_args.kwargs["days_since_first_connected"] == 40

    @patch("products.slack_app.backend.api._proxy_event_to_region")
    @patch("products.slack_app.backend.services.slack_user_info.SlackUserProfileCache.objects.filter")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_uninstalled_db_failure_still_acks_and_fans_out(self, mock_filter, mock_proxy):
        # A transient DB error during the cache clear must not raise: Slack acks
        # retries without reprocessing, so a 500 would lose the event — and the
        # cross-region fan-out that follows the clear would be skipped too.
        from django.db.utils import DatabaseError

        mock_filter.side_effect = DatabaseError("connection lost")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, {"type": "app_uninstalled"}, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_proxy.assert_called_once()

    @parameterized.expand(
        [
            (
                "resolves_pending_picker",
                True,
                "<@U_BOT> use posthog/posthog-js",
                ["posthog/posthog", "posthog/posthog-js"],
                False,
                True,
            ),
            (
                "repo_not_in_connected_list_starts_new_workflow",
                True,
                "<@U_BOT> use posthog/unknown-repo",
                ["posthog/posthog", "posthog/posthog-js"],
                True,
                False,
            ),
            (
                "no_pending_picker_starts_new_workflow",
                False,
                "<@U_BOT> use posthog/posthog-js",
                ["posthog/posthog", "posthog/posthog-js"],
                True,
                False,
            ),
        ]
    )
    @patch("products.slack_app.backend.api._get_full_repo_names")
    @patch("products.slack_app.backend.api.SlackIntegration")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_explicit_repo_followup_handling(
        self,
        _name,
        has_pending_picker: bool,
        event_text: str,
        repo_list: list[str],
        expect_new_workflow: bool,
        expect_picker_resolution: bool,
        mock_sync_connect,
        mock_asyncio_run,
        mock_slack_cls,
        mock_get_repos,
    ):
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        mock_get_repos.return_value = repo_list
        # The route runs _missing_posthog_code_slack_scopes against a real SlackIntegration
        # before the picker / workflow path. Since SlackIntegration is mocked wholesale here,
        # explicitly say no scopes are missing so the gate passes through.
        mock_slack_cls.return_value.missing_scopes.return_value = frozenset()

        from products.slack_app.backend.api import (
            ROUTE_HANDLED_LOCALLY,
            _get_pending_repo_picker,
            _set_pending_repo_picker,
            route_posthog_code_event_to_relevant_region,
        )

        if has_pending_picker:
            _set_pending_repo_picker(
                integration_id=self.posthog_code_integration.id,
                channel="C001",
                thread_ts="1234.5678",
                slack_user_id="U123",
                user_id=self.user.id,
                workflow_id="posthog-code-mention-T12345:pending",
                context_token="ctx-1",
                message_ts="1234.7777",
            )
        event = {
            "type": "app_mention",
            "channel": "C001",
            "thread_ts": "1234.5678",
            "user": "U123",
            "text": event_text,
            "ts": "1234.9999",
        }

        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_sync_connect.assert_called_once()
        if expect_picker_resolution:
            mock_sync_connect.return_value.get_workflow_handle.assert_called_once_with(
                "posthog-code-mention-T12345:pending"
            )
            mock_sync_connect.return_value.start_workflow.assert_not_called()
            mock_asyncio_run.assert_called_once()
            mock_slack_cls.return_value.client.chat_update.assert_called_once()
        else:
            mock_sync_connect.return_value.get_workflow_handle.assert_not_called()
            mock_sync_connect.return_value.start_workflow.assert_called_once()
            mock_asyncio_run.assert_called_once()
            mock_slack_cls.return_value.client.chat_update.assert_not_called()

        pending_picker = _get_pending_repo_picker(
            integration_id=self.posthog_code_integration.id,
            channel="C001",
            thread_ts="1234.5678",
            slack_user_id="U123",
        )
        if expect_new_workflow:
            if has_pending_picker:
                assert pending_picker is not None
                assert pending_picker["workflow_id"] == "posthog-code-mention-T12345:pending"
            else:
                assert pending_picker is None
        else:
            assert pending_picker is None

    @parameterized.expand(
        [
            ("edited_field", {"edited": {"user": "U123", "ts": "1234.7777"}}, "ignored:edit", {}),
            ("message_changed_subtype", {"subtype": "message_changed"}, "ignored:edit", {}),
            ("bot_id", {"bot_id": "B0ALERT"}, "ignored:bot_author", {}),
            ("bot_profile", {"bot_profile": {"name": "Mendral", "id": "B0ALERT"}}, "ignored:bot_author", {}),
            # Still dropped, but under its own reason so the volume of app-posted-as-a-human
            # mentions is measurable rather than hidden inside the bot bucket.
            ("app_id", {"app_id": "A0ALERT"}, "ignored:app_authored", {}),
            ("bot_message_subtype", {"subtype": "bot_message"}, "ignored:bot_author", {}),
            ("slackbot_user", {"user": "USLACKBOT"}, "ignored:bot_author", {}),
            # The word count is what tells a bare package paste from a real request the gate
            # ate, so it has to survive onto the captured event, not just the log line.
            (
                "path_mention",
                {"text": "<@U0BOT>/react-native-plugin"},
                "ignored:path_mention",
                {"slack_mention_count": 1, "slack_message_word_count": 1},
            ),
            (
                "path_mention_with_prose",
                {"text": "have a look at <@U0BOT>/posthog-js"},
                "ignored:path_mention",
                {"slack_mention_count": 1, "slack_message_word_count": 5},
            ),
        ]
    )
    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_mention_ignored_does_not_start_workflow(
        self,
        _name,
        ignore_marker: dict,
        expected_drop_reason: str,
        expected_extra_properties: dict,
        mock_sync_connect,
        mock_asyncio_run,
        mock_capture,
    ):
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        ignored_event = {**self.event, **ignore_marker}

        from products.slack_app.backend.api import (
            ROUTE_HANDLED_LOCALLY,
            SLACK_MENTION_DROPPED_EVENT,
            route_posthog_code_event_to_relevant_region,
        )

        result = route_posthog_code_event_to_relevant_region(request, ignored_event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_sync_connect.assert_not_called()
        mock_asyncio_run.assert_not_called()

        # Slack gets a 200 either way, so the drop is only visible if we capture it.
        mock_capture.assert_called_once()
        capture_kwargs = mock_capture.call_args.kwargs
        assert capture_kwargs["event"] == SLACK_MENTION_DROPPED_EVENT
        assert capture_kwargs["properties"]["drop_reason"] == expected_drop_reason
        assert capture_kwargs["properties"]["replied"] is False
        for key, value in expected_extra_properties.items():
            assert capture_kwargs["properties"][key] == value

    @parameterized.expand(
        [
            ("bare_top_level_mention", {"text": "<@U0BOT>"}, False),
            ("bare_mention_inside_a_thread", {"text": "<@U0BOT>", "thread_ts": "1000.0000"}, True),
            ("mention_with_a_request", {"text": "<@U0BOT> how many signups last week"}, True),
        ]
    )
    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch("products.slack_app.backend.api._post_slack_user_feedback", return_value=True)
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_bare_mention_is_answered_without_a_run(
        self,
        _name,
        overrides,
        expect_workflow,
        mock_sync_connect,
        mock_asyncio_run,
        mock_post_feedback,
        mock_capture,
    ):
        from products.slack_app.backend.api import (
            SLACK_MENTION_DROPPED_EVENT,
            route_posthog_code_event_to_relevant_region,
        )
        from products.slack_app.backend.services.bare_mention import BARE_MENTION_REPLY, awaited_request_from

        message_ts = f"{time.time() - 5:.6f}"
        event = {**self.event, "ts": message_ts, **overrides}
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert mock_sync_connect.called is expect_workflow
        awaited_from = awaited_request_from("T12345", "C001", message_ts, now=time.time())
        if expect_workflow:
            mock_post_feedback.assert_not_called()
            assert awaited_from is None
        else:
            assert mock_post_feedback.call_args.args[4] == BARE_MENTION_REPLY
            assert awaited_from == "U123"
            captured = {call.kwargs["event"]: call.kwargs["properties"] for call in mock_capture.call_args_list}
            assert captured[SLACK_MENTION_DROPPED_EVENT]["drop_reason"] == "bare_mention"
            assert captured[SLACK_MENTION_DROPPED_EVENT]["replied"] is True

    @patch("products.slack_app.backend.api._post_slack_user_feedback", return_value=True)
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_edit_that_adds_the_request_to_a_bare_mention_starts_a_run(
        self, mock_sync_connect, mock_asyncio_run, mock_post_feedback
    ):
        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region
        from products.slack_app.backend.services.bare_mention import awaited_request_from

        now = time.time()
        message_ts = f"{now - 20:.6f}"
        bare = {**self.event, "ts": message_ts, "text": "<@U0BOT>"}
        edited = {
            **bare,
            "text": "<@U0BOT> how many signups last week",
            "edited": {"user": "U123", "ts": f"{now:.6f}"},
        }
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        route_posthog_code_event_to_relevant_region(request, bare, "T12345")
        mock_sync_connect.assert_not_called()
        assert awaited_request_from("T12345", "C001", message_ts, now=now) == "U123"
        route_posthog_code_event_to_relevant_region(request, edited, "T12345")

        mock_sync_connect.return_value.start_workflow.assert_called_once()
        assert awaited_request_from("T12345", "C001", message_ts, now=now) is None

    @parameterized.expand(
        [
            ("unlinked_member", "stranger@example.com", {}, True),
            ("known_member", "dev@example.com", {}, True),
            ("other_workspace_guest", "stranger@example.com", {"user_team": "T_OTHER"}, False),
        ]
    )
    @patch("products.slack_app.backend.api.request_onboarding")
    @patch("products.slack_app.backend.api._post_slack_user_feedback")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_a_mention_starts_the_onboarding_after_the_mention_is_handled(
        self, _name, email, extra, starts, sync_connect, _asyncio_run, _post_feedback, request_onboarding
    ):
        SlackUserProfileCache.objects.filter(slack_user_id="U123").delete()
        self._seed_slack_user_cache("U123", email)
        calls = MagicMock()
        calls.attach_mock(sync_connect, "mention_workflow")
        calls.attach_mock(request_onboarding, "onboarding")

        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        route_posthog_code_event_to_relevant_region(request, {**self.event, **extra}, "T12345")

        assert request_onboarding.called is starts
        if starts:
            assert request_onboarding.call_args.args[1] == "U123"
            assert request_onboarding.call_args.kwargs == {"may_start": True, "start_only": True}
            # A slow onboarding start must not delay the answer, so it runs after the mention's own workflow start.
            order = [call[0] for call in calls.mock_calls if call[0] in ("mention_workflow", "onboarding")]
            assert order[-1] == "onboarding"

    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch("products.slack_app.backend.api._post_slack_user_feedback")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_mention_from_unknown_user_posts_in_thread_failure_reply(
        self, mock_sync_connect, mock_asyncio_run, mock_post_feedback, mock_capture
    ):
        # A Slack user whose email doesn't map to any PostHog ``User`` in any connected
        # org gets a public in-thread "Sorry, I couldn't find <email>…" reply that names
        # the looked-up Slack email so they can self-correct. The mention is still
        # captured to product analytics so the unknown-user funnel keeps its coverage.
        # No workflow starts.
        SlackUserProfileCache.objects.filter(slack_user_id="U123").delete()
        self._seed_slack_user_cache("U123", "stranger@example.com")
        self.posthog_code_integration.config = {**self.posthog_code_integration.config, "app_id": "A123"}
        self.posthog_code_integration.save()
        mock_post_feedback.return_value = True

        from products.slack_app.backend.api import (
            ROUTE_HANDLED_LOCALLY,
            SLACK_MENTION_DROPPED_EVENT,
            route_posthog_code_event_to_relevant_region,
        )

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_sync_connect.assert_not_called()
        mock_asyncio_run.assert_not_called()

        # Failure reply is posted in-thread and names the looked-up Slack email so the
        # user can spot a wrong-email mismatch against their PostHog account.
        mock_post_feedback.assert_called_once()
        feedback_text = mock_post_feedback.call_args.args[4]
        assert "stranger@example.com" in feedback_text
        # The install holds the identity scopes, so the reply points to linking an existing
        # account. An invite to the Slack email can't be accepted from a different email.
        assert "Settings > Personal integrations" in feedback_text
        assert "<slack://app?team=T12345&id=A123&tab=home|my Home tab>" in feedback_text
        assert mock_post_feedback.call_args.kwargs.get("prefer_thread_message") is True

        # The mention is still reported to analytics with ``posthog_user_identified=False``
        # so the unknown-user volume stays comparable to the known-user funnel, and the
        # drop itself is captured so the unanswered mention is queryable.
        captured = {call.kwargs["event"]: call.kwargs["properties"] for call in mock_capture.call_args_list}
        assert captured["posthog code slack mention received"]["posthog_user_identified"] is False
        assert captured[SLACK_MENTION_DROPPED_EVENT]["drop_reason"] == "user_unresolved:user_not_found"
        assert captured[SLACK_MENTION_DROPPED_EVENT]["replied"] is True
        assert captured[SLACK_MENTION_DROPPED_EVENT]["slack_email_available"] is True
        assert captured[SLACK_MENTION_DROPPED_EVENT]["posthog_account_exists"] is False

    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch("products.slack_app.backend.api._post_slack_user_ephemeral")
    @patch("products.slack_app.backend.api._post_slack_user_feedback")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_unknown_user_in_unapproved_ext_shared_channel_replies_ephemerally(
        self, mock_sync_connect, mock_asyncio_run, mock_post_feedback, mock_post_ephemeral, mock_capture
    ):
        # Externally-shared channels that haven't been approved must not receive a
        # channel-visible "Sorry, I couldn't find <email>" post, which would expose the
        # integration's existence (and the user's email) to non-org members. The
        # mentioner still gets the reason as an ephemeral instead of silence.
        SlackUserProfileCache.objects.filter(slack_user_id="U123").delete()
        self._seed_slack_user_cache("U123", "stranger@example.com")
        mock_post_ephemeral.return_value = True

        from products.slack_app.backend.api import (
            ROUTE_HANDLED_LOCALLY,
            SLACK_MENTION_DROPPED_EVENT,
            route_posthog_code_event_to_relevant_region,
        )

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345", is_ext_shared_channel=True)

        assert result == ROUTE_HANDLED_LOCALLY
        mock_sync_connect.assert_not_called()
        mock_asyncio_run.assert_not_called()
        # ``_post_slack_user_feedback`` falls back to a channel post, so it must stay out
        # of this path entirely.
        mock_post_feedback.assert_not_called()
        mock_post_ephemeral.assert_called_once()
        # ``self.event`` is a top-level mention, so the ephemeral must not be anchored to
        # a thread: Slack wouldn't render it on the channel view the mentioner is on.
        assert mock_post_ephemeral.call_args.args[3] is None
        assert "stranger@example.com" in mock_post_ephemeral.call_args.args[4]

        captured = {call.kwargs["event"]: call.kwargs["properties"] for call in mock_capture.call_args_list}
        assert captured[SLACK_MENTION_DROPPED_EVENT]["drop_reason"] == "user_unresolved:user_not_found"
        assert captured[SLACK_MENTION_DROPPED_EVENT]["replied"] is True

    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_mention_filters_candidates_to_user_accessible_only(self, mock_sync_connect, mock_asyncio_run):
        # When the workspace spans two orgs and the resolved PostHog user only
        # belongs to one of them, ``resolve_from_candidates`` filters the other
        # out so the workflow runs against the accessible integration.
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        other_integration = Integration.objects.create(
            team=other_team,
            kind="slack",
            integration_id="T12345",
            config=self.posthog_code_integration.config,
            sensitive_config={"access_token": "xoxb-other"},
        )

        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        mock_sync_connect.return_value.start_workflow.assert_called_once()
        workflow_inputs = mock_sync_connect.return_value.start_workflow.call_args.kwargs["start_signal_args"][0]
        # The user belongs to ``self.organization`` only, so only that integration
        # should be the mention target — ``other_integration`` is filtered out.
        assert workflow_inputs.integration_id == self.posthog_code_integration.id
        assert workflow_inputs.integration_id != other_integration.id

    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_mention_excludes_private_team_when_user_lacks_access_control_grant(
        self, mock_sync_connect, mock_asyncio_run
    ):
        # Regression: ``user.teams`` reads its access-control flag from a single
        # ``Organization.first()`` row, so a Slack user spanning an
        # ACCESS_CONTROL-enabled org and a non-AC org can otherwise appear to
        # have access to a private project they were never granted. The
        # per-team ``effective_membership_level`` check must drop that
        # integration before the workflow starts.
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.access_control import AccessControl

        ac_org = Organization.objects.create(name="AC Org")
        # The ``pre_save`` signal on ``Organization`` resets
        # ``available_product_features`` to ``[]`` on insert, so set it after the
        # initial save to opt the org into per-team access-control checks.
        ac_org.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        ac_org.save()
        private_team = Team.objects.create(organization=ac_org, name="Private Team")
        AccessControl.objects.create(
            team=private_team,
            resource="project",
            resource_id=str(private_team.id),
            organization_member=None,
            role=None,
            access_level="none",
        )
        OrganizationMembership.objects.create(organization=ac_org, user=self.user)
        private_integration = Integration.objects.create(
            team=private_team,
            kind="slack",
            integration_id="T12345",
            config=self.posthog_code_integration.config,
            sensitive_config={"access_token": "xoxb-private"},
        )

        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        mock_sync_connect.return_value.start_workflow.assert_called_once()
        workflow_inputs = mock_sync_connect.return_value.start_workflow.call_args.kwargs["start_signal_args"][0]
        assert workflow_inputs.integration_id == self.posthog_code_integration.id
        assert workflow_inputs.integration_id != private_integration.id

    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_mention_passes_resolved_user_id_into_workflow_inputs(self, mock_sync_connect, mock_asyncio_run):
        # The routing layer must propagate the resolved PostHog user id into the
        # mention workflow inputs so the workflow can skip its legacy in-workflow
        # resolve activity.
        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        mock_sync_connect.return_value.start_workflow.assert_called_once()
        workflow_inputs = mock_sync_connect.return_value.start_workflow.call_args.kwargs["start_signal_args"][0]
        assert workflow_inputs.user_id == self.user.id

    @parameterized.expand(
        [
            ("project_set", "<@UBOT123> project 2", "/posthog project <id>"),
            ("project_show", "<@UBOT123> project", "/posthog project`"),
            ("project_set_workspace", "<@UBOT123> project workspace 2", "/posthog project workspace <id>"),
            ("rules_list", "<@UBOT123> rules list", "/posthog rules list"),
            ("rules_add_no_repo", '<@UBOT123> rules add "investigate flaky tests"', "/posthog rules add"),
            ("help", "<@UBOT123> help", "/posthog help"),
            # Retired on both surfaces, so it points at the listing rather than its slash twin.
            ("deprecated_default_repo", "<@UBOT123> default repo set org/repo", "/posthog help"),
        ]
    )
    @patch("products.slack_app.backend.api._post_slack_user_ephemeral")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_mention_that_reads_as_a_command_is_redirected_and_starts_nothing(
        self, _name, text, expected_pointer, mock_sync_connect, mock_asyncio_run, mock_ephemeral
    ):
        # Unrecognised, ``@PostHog project 2`` becomes a coding task about its own syntax.
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        result = route_posthog_code_event_to_relevant_region(request, {**self.event, "text": text}, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_sync_connect.assert_not_called()
        mock_asyncio_run.assert_not_called()
        assert expected_pointer in mock_ephemeral.call_args.args[4]

    @parameterized.expand(
        [
            (
                "pull_request_command",
                "<@UBOT123> review --deep <https://github.com/acme/widgets/pull/7|acme/widgets#7>",
                "review",
                True,
            ),
            ("anything_else", "<@UBOT123> review --deep <https://github.com/acme/widgets/pull/7>", None, True),
            ("no_subject", "<@UBOT123> can you review this deeply", "review", False),
            ("addressed_to_someone_else", "<@UALICE> review <https://github.com/acme/widgets/pull/7>", "review", False),
        ]
    )
    @patch("products.slack_app.backend.api.bare_mention.clear_awaited_request")
    @patch("products.slack_app.backend.api.get_cached_bot_user_id", return_value="UBOT123")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_mention_with_a_pull_request_command_runs_it_without_the_agent(
        self,
        _name,
        text,
        accepted_verb,
        reaches_commands,
        mock_sync_connect,
        mock_asyncio_run,
        _bot,
        mock_clear_awaited,
    ):
        from posthog.slack.app_mentions import AppMentionHandler

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        mock_accept = MagicMock(return_value=accepted_verb)
        handler = AppMentionHandler(may_handle=lambda raw: "github.com/" in raw, handle=mock_accept)
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        with patch.dict("posthog.slack.app_mentions._handlers", {"test": handler}, clear=True):
            result = route_posthog_code_event_to_relevant_region(request, {**self.event, "text": text}, "T12345")

        if reaches_commands:
            mention = mock_accept.call_args.args[0]
            assert mention.text == "review --deep https://github.com/acme/widgets/pull/7"
            assert mention.organization_ids == (str(self.organization.id),)
            assert mention.user_ids[0] == self.user.id
            assert (mention.channel, mention.thread_ts, mention.message_ts) == ("C001", "1234.5678", "1234.5678")
        if not reaches_commands:
            mock_accept.assert_not_called()
        if accepted_verb and reaches_commands:
            assert result == ROUTE_HANDLED_LOCALLY
            mock_sync_connect.assert_not_called()
            # A bare mention earlier in the thread waited for this request, so a later reply is not one.
            mock_clear_awaited.assert_called_once_with("T12345", "C001", "1234.5678")
            return
        mock_sync_connect.return_value.start_workflow.assert_called_once()

    @patch("products.slack_app.backend.api.linked_posthog_user_ids", side_effect=OperationalError("statement timeout"))
    @patch("products.slack_app.backend.api.get_cached_bot_user_id", return_value="UBOT123")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_a_failed_linked_account_lookup_leaves_the_mention_to_the_agent(
        self, mock_sync_connect, _asyncio_run, _bot, _linked
    ):
        from posthog.slack.app_mentions import AppMentionHandler

        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        mock_accept = MagicMock()
        handler = AppMentionHandler(may_handle=lambda raw: "github.com/" in raw, handle=mock_accept)
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        text = "<@UBOT123> review <https://github.com/acme/widgets/pull/7>"

        with patch.dict("posthog.slack.app_mentions._handlers", {"test": handler}, clear=True):
            route_posthog_code_event_to_relevant_region(request, {**self.event, "text": text}, "T12345")

        mock_accept.assert_not_called()
        mock_sync_connect.return_value.start_workflow.assert_called_once()

    @parameterized.expand(
        [
            ("top_level", {}, None),
            ("thread_opener", {"thread_ts": "1234.5678"}, None),
            ("thread_reply", {"thread_ts": "1111.2222"}, "1111.2222"),
        ]
    )
    @patch("products.slack_app.backend.api._post_slack_user_ephemeral")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_mention_command_redirect_anchors_to_the_surface_the_user_is_viewing(
        self, _name, extra_event_fields, expected_anchor, mock_ephemeral
    ):
        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        route_posthog_code_event_to_relevant_region(
            request, {**self.event, "text": "<@UBOT123> help", **extra_event_fields}, "T12345"
        )

        assert mock_ephemeral.call_args.args[3] == expected_anchor

    @patch("products.slack_app.backend.api.handle_posthog_link_unfurl")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_link_shared_routes_to_unfurl(self, mock_unfurl):
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        link_shared_event = {"type": "link_shared", "channel": "C001", "links": []}

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, link_shared_event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_unfurl.assert_called_once()
        passed_integration = mock_unfurl.call_args[0][1]
        assert passed_integration.id == self.posthog_code_integration.id

    @parameterized.expand(
        [
            ("task_link", "https://us.posthog.com/project/{team}/tasks/{task}"),
            (
                "artifact_download_link",
                "https://us.posthog.com/api/projects/{team}/tasks/{task}/runs/{task}/artifacts/a1/download/",
            ),
        ]
    )
    @patch("products.slack_app.backend.api.handle_posthog_link_unfurl")
    @patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=False)
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_link_shared_routes_to_project_integration(self, _name, url_template, mock_claims, mock_unfurl):
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_integration = Integration.objects.create(
            team=other_team,
            kind="slack",
            integration_id="T12345",
            config=self.posthog_code_integration.config,
            sensitive_config=self.posthog_code_integration.sensitive_config,
        )
        task_id = "e1452e73-2055-4305-a9de-c9912efa78a3"
        event = {
            "type": "link_shared",
            "channel": "C001",
            "links": [{"url": url_template.format(team=other_team.id, task=task_id)}],
        }

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_unfurl.assert_called_once_with(event, other_integration)

    @patch("products.slack_app.backend.api.handle_posthog_link_unfurl")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_link_shared_without_project_id_follows_workspace_default(self, mock_unfurl):
        # A short ``/i/:short_id`` link names no project, so the workspace default is the only
        # signal about which connected project the workspace works in. Picking the oldest install
        # instead sends the lookup to a team that doesn't hold the insight, and nothing unfurls.
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_integration = Integration.objects.create(
            team=other_team,
            kind="slack",
            integration_id="T12345",
            config=self.posthog_code_integration.config,
            sensitive_config=self.posthog_code_integration.sensitive_config,
        )
        SlackSettings.objects.create(
            slack_workspace_id="T12345",
            slack_user_id=None,
            default_integration=other_integration,
        )
        event = {
            "type": "link_shared",
            "channel": "C001",
            "user": "U123",
            "message_ts": "1234.5678",
            "links": [{"url": "https://us.posthog.com/i/abc123"}],
        }

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_unfurl.assert_called_once_with(event, other_integration)

    @patch("products.slack_app.backend.api.handle_posthog_link_unfurl")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_link_shared_ignores_project_named_only_by_an_unfurlable_link(self, mock_unfurl):
        # Sharing a replay link next to an insight link is routine. The replay carries a project id
        # but can never be unfurled, so letting it name the project sends the insight lookup to a
        # team that doesn't hold it — or, across two projects, suppresses the message entirely.
        other_team = Team.objects.create(organization=self.organization, name="Other")
        Integration.objects.create(
            team=other_team,
            kind="slack",
            integration_id="T12345",
            config=self.posthog_code_integration.config,
            sensitive_config=self.posthog_code_integration.sensitive_config,
        )
        event = {
            "type": "link_shared",
            "channel": "C001",
            "user": "U123",
            "message_ts": "1234.5678",
            "links": [
                {"url": f"https://us.posthog.com/project/{other_team.id}/replay/abc"},
                {"url": f"https://us.posthog.com/project/{self.team.pk}/insights/abc123"},
            ],
        }

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_unfurl.assert_called_once_with(event, self.posthog_code_integration)

    @patch("products.slack_app.backend.api.handle_posthog_link_unfurl")
    @patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=None)
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_link_shared_for_this_region_skips_precedence_probe(self, mock_claims, mock_unfurl):
        # A link whose host names this region belongs here. Deferring to the other region on an
        # inconclusive probe would hand it to a region that cannot resolve it, and the unfurl is lost.
        event = {
            "type": "link_shared",
            "channel": "C001",
            "user": "U123",
            "message_ts": "1234.5678",
            "links": [{"url": f"https://us.posthog.com/project/{self.team.pk}/insights/abc123"}],
        }

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_claims.assert_not_called()
        mock_unfurl.assert_called_once_with(event, self.posthog_code_integration)

    @patch("products.slack_app.backend.api.handle_posthog_link_unfurl")
    @patch("products.slack_app.backend.api._proxy_event_and_return_route", return_value="proxied")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_link_shared_for_other_region_forwards_before_resolving(self, mock_proxy, mock_unfurl):
        # Project ids are issued per region, so this region holding a project of the same number
        # means nothing for an eu.posthog.com link. Resolving it locally looks the resource up in an
        # unrelated project, finds nothing, and stays silent — the event has to cross first.
        event = {
            "type": "link_shared",
            "channel": "C001",
            "user": "U123",
            "message_ts": "1234.5678",
            "links": [{"url": f"https://eu.posthog.com/project/{self.team.pk}/insights/abc123"}],
        }

        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == "proxied"
        mock_proxy.assert_called_once()
        mock_unfurl.assert_not_called()

    @patch("products.slack_app.backend.api.handle_posthog_link_unfurl")
    @patch("products.slack_app.backend.api._proxy_event_and_return_route", return_value="proxied")
    @patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=True)
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_link_shared_without_region_in_host_yields_to_workspace_owner(self, mock_claims, mock_proxy, mock_unfurl):
        # A bare posthog.com link names no region, so ownership falls back to the workspace-level
        # precedence every other surface uses. Asking per-project instead compares team ids across
        # two independent numbering spaces, which answers "no" and pins the event to this region.
        event = {
            "type": "link_shared",
            "channel": "C001",
            "user": "U123",
            "message_ts": "1234.5678",
            "links": [{"url": "https://posthog.com/i/abc123"}],
        }

        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")
        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == "proxied"
        assert "team_id" not in mock_claims.call_args.kwargs
        mock_unfurl.assert_not_called()

    @patch("products.slack_app.backend.api.handle_posthog_link_unfurl")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_link_shared_works_with_only_notifications_integration(self, mock_unfurl):
        # Delete the coding-agent integration and create a notifications-only integration for same workspace
        self.posthog_code_integration.delete()
        Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T12345",
            sensitive_config={"access_token": "xoxb-notifications"},
        )
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        link_shared_event = {"type": "link_shared", "channel": "C001", "links": []}

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, link_shared_event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_unfurl.assert_called_once()
        # Don't assert on which integration row was passed: "first row by id" picking is a known
        # limitation for multi-team workspaces and shouldn't be baked into the test contract.
        passed_integration = mock_unfurl.call_args[0][1]
        assert passed_integration.integration_id == "T12345"

    @patch("products.slack_app.backend.api._proxy_event_and_return_route")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_us_no_local_proxies_to_eu(self, mock_proxy):
        mock_proxy.return_value = "proxied"
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        from products.slack_app.backend.api import ROUTE_PROXIED, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T_UNKNOWN")

        assert result == ROUTE_PROXIED
        mock_proxy.assert_called_once()
        assert mock_proxy.call_args.args[1] == "eu.posthog.com"

    @patch("products.slack_app.backend.api._proxy_event_and_return_route")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_proxy_failure_returns_proxy_failed(self, mock_proxy):
        mock_proxy.return_value = "proxy_failed"
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        from products.slack_app.backend.api import ROUTE_PROXY_FAILED, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T_UNKNOWN")

        assert result == ROUTE_PROXY_FAILED

    @patch("products.slack_app.backend.api._proxy_event_and_return_route")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_no_local_with_loop_header_returns_no_integration(self, mock_sync_connect, mock_asyncio_run, mock_proxy):
        request = self.factory.post(
            "/slack/event-callback/",
            HTTP_HOST="us.posthog.com",
            headers={"x-posthog-region-proxied": "1"},
        )

        from products.slack_app.backend.api import ROUTE_NO_INTEGRATION, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T_UNKNOWN")

        assert result == ROUTE_NO_INTEGRATION
        mock_sync_connect.assert_not_called()
        mock_asyncio_run.assert_not_called()
        mock_proxy.assert_not_called()

    @parameterized.expand(
        [("local", "eu.posthog.com", True, "handled_locally"), ("remote", "us.posthog.com", False, "proxied")]
    )
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    @patch("products.slack_app.backend.api._start_mention_workflow", return_value="handled_locally")
    @patch("products.slack_app.backend.api._proxy_event_and_return_route", return_value="proxied")
    @patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=True)
    def test_report_reply_routes_to_owning_region(self, _name, host, local, expected, probe, proxy, start):
        from products.signals.backend.models import SignalReport, SignalReportSlackThread
        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        if local:
            report = SignalReport.objects.create(team=self.team, title="Report", summary="Summary")
            SignalReportSlackThread.objects.for_team(self.team.id).create(
                team=self.team,
                report=report,
                integration=self.posthog_code_integration,
                slack_workspace_id="T12345",
                channel="C001",
                thread_ts="1234.1",
            )
        event = {**self.event, "thread_ts": "1234.1"}
        result = route_posthog_code_event_to_relevant_region(
            self.factory.post("/slack/event-callback/", HTTP_HOST=host), event, "T12345"
        )
        assert result == expected
        assert start.call_count == int(local)
        assert proxy.call_count == int(not local)
        if local:
            probe.assert_not_called()
        else:
            assert probe.call_args.kwargs["thread_ts"] == "1234.1"

    @patch("products.slack_app.backend.api.does_other_region_claim_workspace")
    @patch("products.slack_app.backend.api._proxy_event_and_return_route")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_eu_local_match_with_us_lookup_true_proxies_to_us(
        self, mock_sync_connect, mock_asyncio_run, mock_proxy, mock_lookup
    ):
        # EU has the coding-agent install AND US confirms it has the same workspace.
        # US-precedence: EU must defer rather than handle locally.
        mock_lookup.return_value = True
        mock_proxy.return_value = "proxied"
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")

        from products.slack_app.backend.api import ROUTE_PROXIED, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        assert result == ROUTE_PROXIED
        mock_lookup.assert_called_once()
        assert mock_lookup.call_args.kwargs["kinds"] == ["slack"]
        mock_proxy.assert_called_once()
        assert mock_proxy.call_args.args[1] == "us.posthog.com"
        mock_sync_connect.assert_not_called()
        mock_asyncio_run.assert_not_called()

    @patch("products.slack_app.backend.api.does_other_region_claim_workspace")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_eu_local_match_with_us_lookup_false_handles_locally(
        self, mock_sync_connect, mock_asyncio_run, mock_lookup
    ):
        mock_lookup.return_value = False
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_lookup.assert_called_once()
        mock_sync_connect.assert_called_once()
        mock_sync_connect.return_value.start_workflow.assert_called_once()

    @patch("products.slack_app.backend.api.does_other_region_claim_workspace")
    @patch("products.slack_app.backend.api._proxy_event_and_return_route")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_eu_local_match_with_us_lookup_failure_optimistically_proxies(
        self, mock_sync_connect, mock_asyncio_run, mock_proxy, mock_lookup
    ):
        # Lookup returns None on transport failure / bad response. We optimistically proxy to US
        # rather than handle locally: during cutover both regions hold a row, US is the rightful
        # owner, and one flake should not pin the event to EU. If US in fact has no row it sees
        # the proxied event with the loop header set and drops, which matches the prior outcome.
        mock_lookup.return_value = None
        mock_proxy.return_value = "proxied"
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")

        from products.slack_app.backend.api import ROUTE_PROXIED, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        assert result == ROUTE_PROXIED
        mock_lookup.assert_called_once()
        mock_proxy.assert_called_once()
        assert mock_proxy.call_args.args[1] == "us.posthog.com"
        mock_sync_connect.assert_not_called()

    @patch("products.slack_app.backend.api.does_other_region_claim_workspace")
    @patch("products.slack_app.backend.api._proxy_event_and_return_route")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_eu_no_local_proxies_to_us_without_lookup(self, mock_proxy, mock_lookup):
        mock_proxy.return_value = "proxied"
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")

        from products.slack_app.backend.api import ROUTE_PROXIED, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T_UNKNOWN")

        assert result == ROUTE_PROXIED
        # No need to ask "do you have it" when we know we don't and just have to defer.
        mock_lookup.assert_not_called()
        mock_proxy.assert_called_once()
        assert mock_proxy.call_args.args[1] == "us.posthog.com"

    @patch("products.slack_app.backend.api.does_other_region_claim_workspace")
    @patch("products.slack_app.backend.api._proxy_event_and_return_route")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="DEV")
    def test_hosted_dev_does_not_cross_region_proxy(self, mock_sync_connect, mock_asyncio_run, mock_proxy, mock_lookup):
        # The hosted dev environment (app.dev.posthog.dev) runs as a single region and must not
        # probe or proxy to us.posthog.com — it has no row in that workspace and the upstream
        # responds 403 to every such hit (regression for slack_app_region_proxy_non_success).
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="app.dev.posthog.dev")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_lookup.assert_not_called()
        mock_proxy.assert_not_called()
        mock_sync_connect.assert_called_once()

    @patch("products.slack_app.backend.api._proxy_event_and_return_route")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="DEV")
    def test_hosted_dev_no_local_match_drops_instead_of_proxying(self, mock_proxy):
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="app.dev.posthog.dev")

        from products.slack_app.backend.api import ROUTE_NO_INTEGRATION, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T_UNKNOWN")

        assert result == ROUTE_NO_INTEGRATION
        mock_proxy.assert_not_called()

    @patch("products.slack_app.backend.api.does_other_region_claim_workspace")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_eu_local_match_with_loop_header_skips_lookup_and_handles(
        self, mock_sync_connect, mock_asyncio_run, mock_lookup
    ):
        # If the other region forwarded the event to us we already know they couldn't handle it;
        # skipping the lookup avoids ping-pong and a wasted round trip.
        request = self.factory.post(
            "/slack/event-callback/",
            HTTP_HOST="eu.posthog.com",
            headers={"x-posthog-region-proxied": "1"},
        )

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_lookup.assert_not_called()
        mock_sync_connect.assert_called_once()

    @parameterized.expand(
        [
            # Pre-2026-05-04 prod installs only granted the 4 base scopes.
            ("four_base_scopes", "channels:read,groups:read,chat:write,chat:write.customize", False),
            # Fail-closed when the scope field is absent entirely.
            ("no_scope_field", None, False),
            # Follow-up mentions in an existing thread must also be gated.
            ("followup_with_partial_scopes", "channels:read,chat:write", True),
        ]
    )
    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch.object(SlackIntegration, "client", new_callable=PropertyMock)
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_mention_with_missing_scopes_posts_reauth_and_skips_workflow(
        self,
        _name,
        scope_value: str | None,
        seed_pending_picker: bool,
        mock_sync_connect,
        mock_asyncio_run,
        mock_slack_client,
        mock_capture,
    ):
        if scope_value is None:
            self.posthog_code_integration.config = {}
        else:
            self.posthog_code_integration.config["scope"] = scope_value
        self.posthog_code_integration.save(update_fields=["config"])

        from products.slack_app.backend.api import (
            ROUTE_HANDLED_LOCALLY,
            _set_pending_repo_picker,
            route_posthog_code_event_to_relevant_region,
        )

        if seed_pending_picker:
            _set_pending_repo_picker(
                integration_id=self.posthog_code_integration.id,
                channel="C001",
                thread_ts="1234.5678",
                slack_user_id="U123",
                user_id=self.user.id,
                workflow_id="posthog-code-mention-T12345:pending",
                context_token="ctx-1",
                message_ts="1234.7777",
            )

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        event = {
            "type": "app_mention",
            "channel": "C001",
            "user": "U123",
            "ts": "1234.5678",
            "thread_ts": "1234.5678",
            "text": "<@U0BOT> how many signups last week",
        }

        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_sync_connect.assert_not_called()
        mock_sync_connect.return_value.get_workflow_handle.assert_not_called()
        mock_asyncio_run.assert_not_called()
        mock_slack_client.return_value.chat_postMessage.assert_called_once()

        feedback_text = mock_slack_client.return_value.chat_postMessage.call_args.kwargs["text"]
        assert "missing" in feedback_text.lower() and "reconnect" in feedback_text.lower()
        dropped = next(
            c.kwargs["properties"]
            for c in mock_capture.call_args_list
            if c.kwargs["event"] == SLACK_MENTION_DROPPED_EVENT
        )
        assert (dropped["drop_reason"], dropped["replied"], dropped["reply_surface"]) == (
            "missing_scopes",
            True,
            "thread",
        )
        assert dropped["admin_notice_queued"] is True
        # The message enumerates scopes that are actually missing (e.g. app_mentions:read is
        # never in a pre-2026-05-04 install). Scopes the install already has must not appear.
        assert "app_mentions:read" in feedback_text
        if scope_value and "chat:write.customize" in scope_value:
            assert "chat:write.customize" not in feedback_text

    @patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=False)
    @patch("products.slack_app.backend.api._post_slack_user_feedback")
    @patch("ee.billing.quota_limiting.is_team_limited", return_value=True)
    @patch("products.slack_app.backend.api.SlackIntegration")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_over_quota_team_still_starts_workflow_for_in_workflow_enforcement(
        self,
        mock_sync_connect,
        mock_asyncio_run,
        mock_slack_cls,
        _mock_is_team_limited,
        mock_post_feedback,
        _mock_us_claim,
    ):
        mock_slack_instance = mock_slack_cls.return_value
        mock_slack_instance.missing_scopes.return_value = set()

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")
        event = {
            "type": "app_mention",
            "channel": "C001",
            "user": "U123",
            "ts": "1234.5678",
            "thread_ts": "1234.5678",
            "text": "<@U0BOT> how many signups last week",
        }

        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        # Quota enforcement now lives entirely inside the workflow — the webhook
        # always schedules it, and the activity-level gate posts the denial
        # before any billable LLM call. This guarantees a single owner for the
        # quota decision instead of dual gating.
        mock_sync_connect.assert_called_once()
        mock_asyncio_run.assert_called_once()
        mock_post_feedback.assert_not_called()


class TestChannelApprovalGate(TestCase):
    """Gate covering the externally-shared-channel approval flow.

    The gate fires only when the Slack event envelope reports
    ``is_ext_shared_channel=True`` and no ``SlackChannel`` row with
    ``approved_at`` exists for ``(workspace, channel)``.
    """

    def setUp(self):
        from django.utils import timezone

        from products.slack_app.backend.services.slack_scopes import REQUIRED_SLACK_SCOPES

        cache.clear()
        # The shared channels switch applies only behind the flag, which a test case turns on itself.
        flag = patch(
            "products.slack_app.backend.logic.shared_channels.is_slack_app_web_settings_enforced", return_value=False
        )
        flag.start()
        self.addCleanup(flag.stop)
        self.factory = RequestFactory()
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create(email="dev@example.com", distinct_id="user-1")
        OrganizationMembership.objects.create(organization=self.organization, user=self.user)
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T12345",
            config={"scope": ",".join(sorted(REQUIRED_SLACK_SCOPES))},
            sensitive_config={"access_token": "xoxb-posthog-code-test"},
        )
        # Routing now resolves the Slack user to a PostHog user before any
        # channel-approval logic runs. Seed the cache so the gate has something
        # to resolve without calling Slack.
        SlackUserProfileCache.objects.create(
            integration=self.integration,
            slack_user_id="U123",
            email="dev@example.com",
            display_name="Dev",
            real_name="Dev User",
            refreshed_at=timezone.now(),
        )
        self.event = {
            "type": "app_mention",
            "channel": "C_EXT",
            "user": "U123",
            "ts": "1234.5678",
            "text": "<@U0BOT> how many signups last week",
        }

    @patch("products.slack_app.backend.api._post_channel_approval_prompt")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_external_channel_without_approval_posts_prompt(self, mock_sync_connect, mock_asyncio_run, mock_prompt):
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345", is_ext_shared_channel=True)

        assert result == ROUTE_HANDLED_LOCALLY
        mock_prompt.assert_called_once()
        mock_sync_connect.assert_not_called()
        mock_asyncio_run.assert_not_called()

    @patch("products.slack_app.backend.api._post_channel_approval_prompt")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_external_channel_with_approval_starts_workflow(self, mock_sync_connect, mock_asyncio_run, mock_prompt):
        from django.utils import timezone

        from products.slack_app.backend.models import SlackChannel

        SlackChannel.objects.create(
            slack_workspace_id="T12345",
            slack_channel_id="C_EXT",
            approved_at=timezone.now(),
            approved_by=self.user,
        )
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345", is_ext_shared_channel=True)

        assert result == ROUTE_HANDLED_LOCALLY
        mock_prompt.assert_not_called()
        mock_sync_connect.assert_called_once()
        mock_sync_connect.return_value.start_workflow.assert_called_once()
        mock_asyncio_run.assert_called_once()

    @parameterized.expand(
        [
            ("switch_ignored_without_the_flag", False, False, True, "workflow"),
            ("switch_off_beats_an_approval", True, False, True, "turned_off"),
            ("switch_on_still_needs_an_approval", True, True, False, "prompt"),
            ("unset_switch_keeps_existing_approvals", True, None, True, "workflow"),
            ("unset_switch_without_approvals_is_off", True, None, False, "turned_off"),
        ]
    )
    @patch("products.slack_app.backend.api._post_slack_user_ephemeral", return_value=True)
    @patch("products.slack_app.backend.api._post_channel_approval_prompt")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_workspace_switch_for_shared_channels(
        self,
        _name: str,
        flag_on: bool,
        switch: bool | None,
        approved: bool,
        expected: str,
        mock_sync_connect,
        mock_asyncio_run,
        mock_prompt,
        mock_ephemeral,
    ):
        from django.utils import timezone

        from products.slack_app.backend.logic.shared_channels import SHARED_CHANNELS_TURNED_OFF_MESSAGE
        from products.slack_app.backend.models import SlackChannel

        if switch is not None:
            SlackSettings.objects.create(slack_workspace_id="T12345", external_channels_enabled=switch)
        if approved:
            SlackChannel.objects.create(
                slack_workspace_id="T12345", slack_channel_id="C_EXT", approved_at=timezone.now(), approved_by=self.user
            )
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        with patch(
            "products.slack_app.backend.logic.shared_channels.is_slack_app_web_settings_enforced",
            return_value=flag_on,
        ):
            result = route_posthog_code_event_to_relevant_region(
                request, {**self.event, "thread_ts": "1234.5678"}, "T12345", is_ext_shared_channel=True
            )

        assert result == ROUTE_HANDLED_LOCALLY
        assert mock_sync_connect.return_value.start_workflow.called is (expected == "workflow")
        assert mock_prompt.called is (expected == "prompt")
        # The notice lands in the thread the person mentioned PostHog in.
        notices = [(c.args[3], c.args[4]) for c in mock_ephemeral.call_args_list]
        assert (("1234.5678", SHARED_CHANNELS_TURNED_OFF_MESSAGE) in notices) is (expected == "turned_off")

    @patch("products.slack_app.backend.api._post_channel_approval_prompt")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_non_external_channel_starts_workflow_without_prompt(
        self, mock_sync_connect, mock_asyncio_run, mock_prompt
    ):
        # ``is_ext_shared_channel=False`` mirrors the envelope flag being absent /
        # false; the gate doesn't fire and the workflow starts normally.
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345", is_ext_shared_channel=False)

        assert result == ROUTE_HANDLED_LOCALLY
        mock_prompt.assert_not_called()
        mock_sync_connect.return_value.start_workflow.assert_called_once()
        mock_asyncio_run.assert_called_once()

    @patch("products.slack_app.backend.api._post_channel_approval_prompt")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_pending_row_without_approval_still_prompts(self, mock_sync_connect, mock_asyncio_run, mock_prompt):
        # A row with ``approved_at`` NULL has no semantic weight today, but must not bypass the
        # gate — only ``approved_at`` being set counts as approval.
        from products.slack_app.backend.models import SlackChannel

        SlackChannel.objects.create(
            slack_workspace_id="T12345",
            slack_channel_id="C_EXT",
            approved_at=None,
        )
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        result = route_posthog_code_event_to_relevant_region(request, self.event, "T12345", is_ext_shared_channel=True)

        assert result == ROUTE_HANDLED_LOCALLY
        mock_prompt.assert_called_once()
        mock_sync_connect.assert_not_called()
        mock_asyncio_run.assert_not_called()

    @patch("products.slack_app.backend.api.route_posthog_code_event_to_relevant_region")
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    def test_envelope_ext_shared_flag_is_forwarded_to_router(self, mock_config, mock_route):
        # End-to-end through the HTTP endpoint: the envelope's ``is_ext_shared_channel``
        # must flow into the routing function — otherwise the gate would silently never
        # fire on real Slack traffic.
        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": "secret"}
        mock_route.return_value = "handled_locally"

        envelope = {
            "type": "event_callback",
            "team_id": "T12345",
            "is_ext_shared_channel": True,
            "event": {"type": "app_mention", "channel": "C_EXT", "user": "U123", "ts": "1.0"},
        }
        body = json.dumps(envelope).encode()
        signed = sign_slack_request(body, "secret")
        APIClient().post(
            "/slack/event-callback/",
            data=body,
            content_type="application/json",
            HTTP_X_SLACK_SIGNATURE=signed.signature,
            HTTP_X_SLACK_REQUEST_TIMESTAMP=signed.timestamp,
        )

        mock_route.assert_called_once()
        assert mock_route.call_args.kwargs["is_ext_shared_channel"] is True


class TestAssistantEvents(TestCase):
    def setUp(self):
        from products.slack_app.backend.services.slack_scopes import REQUIRED_SLACK_SCOPES

        cache.clear()
        self.factory = RequestFactory()
        self.organization = Organization.objects.create(name="Assistant Org")
        self.team = Team.objects.create(organization=self.organization, name="Assistant Team")
        self.user = User.objects.create(email="dev@example.com", distinct_id="assistant-user-1")
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T12345",
            config={"scope": ",".join(sorted(REQUIRED_SLACK_SCOPES))},
            sensitive_config={"access_token": "xoxb-test"},
        )

    def _route(self, event: dict):
        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        with override_settings(DEBUG=False):
            return route_posthog_code_event_to_relevant_region(request, event, "T12345")

    def _patch_resolution(self, *, user):
        from products.slack_app.backend.services.integration_resolver import (
            ResolutionResult,
            UserAndIntegrationsResolution,
        )

        load = patch(
            "products.slack_app.backend.api.load_integrations",
            return_value=ResolutionResult(
                integration=self.integration, source="sole_candidate", candidates=[self.integration]
            ),
        )
        resolution = (
            UserAndIntegrationsResolution(
                user=user, integration=self.integration, candidates=[self.integration], source="sole_candidate"
            )
            if user is not None
            else UserAndIntegrationsResolution(failure_reason="user_not_found")
        )
        resolve = patch("products.slack_app.backend.api.resolve_user_for_workspace", return_value=resolution)
        usp = patch("products.slack_app.backend.api._us_should_handle_instead", return_value=False)
        slack = patch("products.slack_app.backend.api.SlackIntegration")
        return load, resolve, usp, slack

    @parameterized.expand([("member", True), ("non_member", False)])
    def test_assistant_thread_started_is_counted_for_everyone_and_greets_only_members(self, _name, is_member):
        load, resolve, usp, slack = self._patch_resolution(user=self.user if is_member else None)
        with (
            load,
            resolve,
            usp,
            slack as slack_cls,
            patch("products.slack_app.backend.analytics.ph_background_capture") as capture,
        ):
            slack_cls.return_value.missing_scopes.return_value = set()
            self._route(
                {
                    "type": "assistant_thread_started",
                    "assistant_thread": {"user_id": "U123", "channel_id": "D001", "thread_ts": "111.222"},
                }
            )

        assert slack_cls.return_value.client.assistant_threads_setSuggestedPrompts.called is is_member
        captured = capture.return_value.call_args.kwargs
        assert captured["event"] == "slack app assistant thread started"
        assert captured["properties"]["posthog_user_identified"] is is_member

    def test_context_changed_caches_viewed_channel(self):
        from products.slack_app.backend.api import _get_assistant_channel_context

        load, resolve, usp, slack = self._patch_resolution(user=self.user)
        with load, resolve, usp, slack:
            self._route(
                {
                    "type": "assistant_thread_context_changed",
                    "assistant_thread": {
                        "user_id": "U123",
                        "channel_id": "D001",
                        "thread_ts": "111.222",
                        "context": {"channel_id": "C999"},
                    },
                }
            )
        assert _get_assistant_channel_context(self.integration.id, "D001", "111.222") == "C999"

    def test_dm_message_starts_agent(self):
        load, resolve, usp, slack = self._patch_resolution(user=self.user)
        start = patch("products.slack_app.backend.api._start_mention_workflow", return_value="handled_locally")
        with load, resolve, usp, slack as slack_cls, start as mock_start:
            slack_cls.return_value.missing_scopes.return_value = set()
            self._route(
                {
                    "type": "message",
                    "channel_type": "im",
                    "channel": "D001",
                    "user": "U123",
                    "text": "fix the funnel bug",
                    "ts": "111.222",
                }
            )
            slack_cls.return_value.client.assistant_threads_setStatus.assert_not_called()
            mock_start.assert_called_once()

    def test_dm_message_ignores_bot_and_non_im(self):
        start = patch("products.slack_app.backend.api._start_mention_workflow", return_value="handled_locally")
        with start as mock_start:
            self._route(
                {"type": "message", "channel_type": "im", "bot_id": "B1", "channel": "D001", "text": "hi", "ts": "1"}
            )
            self._route(
                {"type": "message", "channel_type": "channel", "channel": "C1", "user": "U1", "text": "hi", "ts": "1"}
            )
            mock_start.assert_not_called()


class TestQueueWorkflowDispatch(TestCase):
    def setUp(self):
        self.enterContext(patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=False))
        from django.utils import timezone

        from products.slack_app.backend.services.slack_scopes import REQUIRED_SLACK_SCOPES

        cache.clear()
        self.factory = RequestFactory()
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create(email="dev@example.com", distinct_id="queue-user-1")
        OrganizationMembership.objects.create(organization=self.organization, user=self.user)
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T12345",
            config={"scope": ",".join(sorted(REQUIRED_SLACK_SCOPES))},
            sensitive_config={"access_token": "xoxb-posthog-code-test"},
        )
        SlackUserProfileCache.objects.create(
            integration=self.integration,
            slack_user_id="U123",
            email="dev@example.com",
            display_name="Dev",
            real_name="Dev User",
            refreshed_at=timezone.now(),
        )

    @parameterized.expand(
        [
            ("top_level_mention_anchors_on_ts", None, "1234.5678"),
            ("threaded_mention_anchors_on_thread_root", "1000.0001", "1000.0001"),
        ]
    )
    @patch("products.slack_app.backend.api.SlackIntegration")
    @patch("products.slack_app.backend.api.asyncio.run")
    @patch("products.slack_app.backend.api.sync_connect")
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_signal_with_starts_conversation_workflow(
        self, _name, thread_ts, expected_anchor, mock_sync_connect, mock_asyncio_run, mock_slack
    ):
        # Every message in a conversation must land in ONE per-thread workflow
        # via signal-with-start — the conversation ID anchors on the thread
        # root so followups reach the same instance.
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region
        from products.slack_app.backend.temporal.slack_app_mention import SlackAppMentionWorkflow

        mock_slack.return_value.missing_scopes.return_value = set()
        event = {
            "type": "app_mention",
            "channel": "C001",
            "user": "U123",
            "ts": "1234.5678",
            "text": "<@U0BOT> how many signups last week",
        }
        if thread_ts:
            event["thread_ts"] = thread_ts
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")

        result = route_posthog_code_event_to_relevant_region(request, event, "T12345")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_sync_connect.return_value.start_workflow.assert_called_once()
        call = mock_sync_connect.return_value.start_workflow.call_args
        assert call.args[0] == SlackAppMentionWorkflow.run
        assert call.kwargs["id"] == f"slack-app-mention-T12345:C001:{expected_anchor}"
        assert call.kwargs["start_signal"] == "new_message"
        message = call.kwargs["start_signal_args"][0]
        assert message.user_id == self.user.id
        assert message.event["ts"] == "1234.5678"
        # Dispatch adds no reaction — the queue workflow reacts only on
        # messages that actually wait behind another one.
        mock_slack.return_value.client.reactions_add.assert_not_called()


class TestUntaggedFollowupPrompt(SimpleTestCase):
    @parameterized.expand(
        [
            ("linked", {"app_id": "A123"}, "<slack://app?team=T12345&id=A123&tab=home|PostHog app Home tab>"),
            ("no_app_id", {}, "PostHog app Home tab"),
        ]
    )
    def test_prompt_shows_where_to_change_the_setting(self, _name, config, expected_label):
        from products.slack_app.backend.api import _post_untagged_followup_prompt

        slack = MagicMock()
        integration = MagicMock(id=1, integration_id="T12345", config=config)
        event = {"channel": "C001", "user": "U123", "thread_ts": "1234.5678"}

        assert _post_untagged_followup_prompt(slack, integration, event, is_ext_shared_channel=False)

        blocks = slack.client.chat_postEphemeral.call_args.kwargs["blocks"]
        assert blocks[-1] == {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"In the {expected_label} you can set what happens in threads you start."}
            ],
        }


class TestPostSlackUserEphemeral(SimpleTestCase):
    @parameterized.expand(
        [
            ("ephemeral", lambda slack, api: api._post_slack_user_ephemeral(slack, "C001", "U123", None, "nope")),
            ("feedback", lambda slack, api: api._post_slack_user_feedback(slack, "C001", "U123", "1.0", "nope")),
        ]
    )
    def test_request_timeout_applies_to_the_client_that_makes_the_call(self, _name, post):
        # ``SlackIntegration.client`` builds a fresh WebClient on every access, so setting
        # the timeout on one access and calling on another leaves the request on the SDK
        # default. Nothing about the app's behavior changes when that happens, so only an
        # assertion on the client instance catches it.
        from products.slack_app.backend import api
        from products.slack_app.backend.api import SLACK_WEBHOOK_TIMEOUT_SECONDS

        built_clients: list[MagicMock] = []

        class _NewClientPerAccess:
            @property
            def client(self) -> MagicMock:
                built_clients.append(MagicMock())
                return built_clients[-1]

        posted = post(cast(SlackIntegration, _NewClientPerAccess()), api)

        assert posted is True
        assert len(built_clients) == 1
        assert built_clients[0].timeout == SLACK_WEBHOOK_TIMEOUT_SECONDS
        built_clients[0].chat_postEphemeral.assert_called_once()

    def test_failed_delivery_is_reported_as_not_replied(self):
        # The drop analytics distinguish "we told them why" from silence, so a Slack
        # rejection must not be reported as a reply.
        from products.slack_app.backend.api import _post_slack_user_ephemeral

        slack = MagicMock()
        slack.client.chat_postEphemeral.side_effect = Exception("ratelimited")

        assert _post_slack_user_ephemeral(slack, "C001", "U123", None, "nope") is False
