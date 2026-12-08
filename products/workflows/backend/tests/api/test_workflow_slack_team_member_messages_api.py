from datetime import timedelta
from typing import Any, cast
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import create_autospec, patch

from django.db import OperationalError
from django.test import override_settings

import redis
import structlog
from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework import status
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse
from structlog.testing import capture_logs

from posthog.constants import AvailableFeature
from posthog.jwt import PosthogJwtAudience, encode_jwt
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.integration import Integration
from posthog.models.user_integration import UserIntegration
from posthog.redis import get_client
from posthog.test.authentication_checks import covers_authentication

from products.access_control.backend.models.access_control import AccessControl
from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.workflows.backend.presentation.views.workflow_slack_team_member_messages import (
    SLACK_DM_TEAM_MEMBER_TEMPLATE_ID,
    WorkflowSlackTeamMemberMessageJWTAuthentication,
)

SECRET = "test-workflow-slack-dm-team-member-jwt"
SLACK_WORKSPACE_ID = "T123"
WORKFLOW_ID = "0193a1b2-0000-7000-8000-000000000001"
ROLLOUT_FLAG = "workflow-slack-dm-team-member-action"


def _slack_member(member_id: str, **overrides: object) -> dict:
    return {"ok": True, "user": {"id": member_id, "team_id": SLACK_WORKSPACE_ID, **overrides}}


def _failures(kind: str) -> float:
    return REGISTRY.get_sample_value("workflows_slack_dm_team_member_failures_total", {"kind": kind}) or 0.0


def _slack_error(
    code: str, headers: dict[str, str] | None = None, status_code: int = 200, data: object = None
) -> SlackApiError:
    response = SlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/chat.postMessage",
        req_args={},
        data=cast(dict, data) if data is not None else ({"ok": False, "error": code} if code else {"ok": False}),
        headers=headers or {},
        status_code=status_code,
    )
    return SlackApiError(code or f"HTTP {status_code}", response)


@override_settings(
    WORKFLOW_SLACK_DM_TEAM_MEMBER_JWT_SECRETS=[SECRET], EMAIL_ENABLED=True, EMAIL_HOST="smtp.example.com"
)
class TestWorkflowSlackTeamMemberMessagesAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        get_client().flushall()
        self.client.logout()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id=SLACK_WORKSPACE_ID,
            sensitive_config={"access_token": "xoxb-test"},
        )
        self.member = User.objects.create_and_join(self.organization, "ada@example.com", None, first_name="Ada")

        self.slack_client = create_autospec(WebClient, instance=True)
        self.slack_client.retry_handlers = []
        self.slack_client.users_info.side_effect = lambda user: _slack_member(user)
        self.slack_directory = {"ada@example.com": "U-by-email"}
        self.slack_client.users_lookupByEmail.side_effect = self._lookup_by_email
        self.slack_client.chat_postMessage.return_value = {"ok": True}
        client_patch = patch("posthog.models.integration.slack.WebClient", return_value=self.slack_client)
        client_patch.start()
        self.addCleanup(client_patch.stop)
        HogFunctionTemplate.objects.create(
            template_id=SLACK_DM_TEAM_MEMBER_TEMPLATE_ID,
            sha="test",
            name="Message team member on Slack",
            code="return event",
            code_language="hog",
            inputs_schema=[],
            type="destination",
            status="hidden",
            category=["Custom"],
            free=True,
        )
        self.flags_on = {(ROLLOUT_FLAG, str(self.team.uuid))}
        flag_patch = patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda key, distinct_id, **_: (key, distinct_id) in self.flags_on,
        )
        flag_patch.start()
        self.addCleanup(flag_patch.stop)

    def _lookup_by_email(self, email: str) -> dict:
        if email not in self.slack_directory:
            raise _slack_error("users_not_found")
        return {"ok": True, "user": {"id": self.slack_directory[email]}}

    def _sent_to(self) -> list[str]:
        return [call.kwargs["channel"] for call in self.slack_client.chat_postMessage.call_args_list]

    def _post(self, idempotency_key: str = "run-1:dm:0", hog_flow_id: str = WORKFLOW_ID, **overrides: Any) -> Any:
        token = encode_jwt(
            {"team_id": self.team.id, "hog_flow_id": hog_flow_id},
            timedelta(minutes=5),
            PosthogJwtAudience.WORKFLOW_SLACK_DM_TEAM_MEMBER,
            signing_key=SECRET,
        )
        body = {
            "integration_id": self.integration.id,
            "recipient": "ada@example.com",
            "text": "Ticket needs you",
            "idempotency_key": idempotency_key,
            **overrides,
        }
        return self.client.post(
            f"/api/projects/{self.team.id}/workflow_slack_team_member_messages/",
            body,
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def _link_slack(self, slack_user_id: str, workspace_id: str = SLACK_WORKSPACE_ID) -> None:
        UserIntegration.objects.create(
            user=self.member,
            kind=UserIntegration.IntegrationKind.SLACK,
            integration_id=slack_user_id,
            config={"slack_team_id": workspace_id},
        )

    @parameterized.expand(
        [
            ("linked_account_wins_over_email", SLACK_WORKSPACE_ID, "U-linked"),
            ("link_to_another_workspace_falls_back_to_email", "T-other", "U-by-email"),
        ]
    )
    @covers_authentication(WorkflowSlackTeamMemberMessageJWTAuthentication)
    def test_sends_dm_to_the_team_member(self, _name: str, linked_workspace: str, expected_member: str) -> None:
        self._link_slack("U-linked", workspace_id=linked_workspace)

        response = self._post(text="From <https://evil.example|Support> <!channel>")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["outcome"], "sent")
        self.assertEqual(response.json()["slack_user_id"], expected_member)
        sent = self.slack_client.chat_postMessage.call_args.kwargs
        self.assertEqual(sent["channel"], expected_member)
        self.assertEqual(sent["text"], "From &lt;https://evil.example|Support&gt; &lt;!channel&gt;")
        self.assertEqual(
            [block["text"]["text"] for block in sent["blocks"]],
            ["From &lt;https://evil.example|Support&gt; &lt;!channel&gt;"],
        )

    @parameterized.expand(
        [
            ("email_in_other_case", lambda member: "ADA@Example.com"),
            ("user_id", lambda member: str(member.id)),
            ("user_uuid", lambda member: str(member.uuid)),
        ]
    )
    def test_recipient_can_be_an_email_or_a_user_id(self, _name: str, recipient_for: Any) -> None:
        User.objects.create_and_join(self.organization, "grace@example.com", None, first_name="Grace")
        self.slack_directory["grace@example.com"] = "U-grace"

        response = self._post(recipient=recipient_for(self.member))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["slack_user_id"], "U-by-email")
        self.assertEqual(self._sent_to(), ["U-by-email"])

    @parameterized.expand([("left_slack", {"deleted": True}), ("became_a_guest", {"is_restricted": True})])
    def test_a_linked_slack_account_that_cannot_get_dms_is_not_replaced_by_the_email_match(
        self, _name: str, linked_state: dict
    ) -> None:
        self._link_slack("U-linked")
        self.slack_client.users_info.side_effect = lambda user: _slack_member(
            user, **(linked_state if user == "U-linked" else {})
        )

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn("could not find Ada", response.json()["detail"])
        self.assertEqual(self._sent_to(), [])

    def test_switched_off_flag_stops_new_sends(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        self.flags_on = {(ROLLOUT_FLAG, str(other_team.uuid)), ("another-flag", str(self.team.uuid))}

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self._sent_to(), [])

    @parameterized.expand(
        [
            ("sdk_raises", TimeoutError("flags timed out")),
            ("sdk_answers_none_after_its_own_timeout", None),
        ]
    )
    def test_flag_that_cannot_be_read_asks_for_a_retry_that_sends_once(
        self, _name: str, sdk_result: Exception | None
    ) -> None:
        before = _failures("flag_unavailable")
        with (
            patch("posthoganalytics.feature_enabled", side_effect=[sdk_result]),
            capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs,
        ):
            failed = self._post(idempotency_key="run-3:dm:0")
        retried = self._post(idempotency_key="run-3:dm:0")

        self.assertEqual(failed.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(_failures("flag_unavailable") - before, 1)
        failure = next(log for log in logs if log["event"] == "slack_dm_team_member_flag_unavailable")
        self.assertEqual(failure["step_dispatch_key"], "run-3:dm:0")
        self.assertEqual(retried.status_code, status.HTTP_200_OK)
        self.assertEqual(self._sent_to(), ["U-by-email"])

    def test_template_that_cannot_be_read_asks_for_a_retry_that_sends_once(self) -> None:
        before = _failures("flag_unavailable")
        with patch.object(HogFunctionTemplate.objects, "filter", side_effect=[OperationalError("database gone")]):
            failed = self._post(idempotency_key="run-4:dm:0")
        retried = self._post(idempotency_key="run-4:dm:0")

        self.assertEqual(failed.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(_failures("flag_unavailable") - before, 1)
        self.assertEqual(retried.status_code, status.HTTP_200_OK)
        self.assertEqual(self._sent_to(), ["U-by-email"])

    @parameterized.expand(
        [("unlinked_member_is_refused", None, []), ("linked_member_still_gets_it", "U-linked", ["U-linked"])]
    )
    def test_instance_without_email_never_resolves_the_member_by_email(
        self, _name: str, linked: str | None, expected_sends: list[str]
    ) -> None:
        if linked:
            self._link_slack(linked)

        with self.settings(EMAIL_HOST=""):
            self._post()

        self.assertEqual(self._sent_to(), expected_sends)
        self.slack_client.users_lookupByEmail.assert_not_called()

    @parameterized.expand(
        [("unlinked_member_is_refused", None, []), ("linked_member_still_gets_it", "U-linked", ["U-linked"])]
    )
    def test_unverified_email_never_resolves_the_member_by_email(
        self, _name: str, linked: str | None, expected_sends: list[str]
    ) -> None:
        self.member.is_email_verified = False
        self.member.save()
        if linked:
            self._link_slack(linked)

        self._post()

        self.assertEqual(self._sent_to(), expected_sends)
        self.slack_client.users_lookupByEmail.assert_not_called()

    def test_retry_of_a_sent_step_replays_after_the_workspace_is_disconnected(self) -> None:
        integration_id = self.integration.id
        self._post()
        self.integration.delete()

        retry = self._post(integration_id=integration_id)

        self.assertEqual(retry.status_code, status.HTTP_200_OK)
        self.assertEqual(retry.json()["outcome"], "sent")
        self.assertEqual(self._sent_to(), ["U-by-email"])

    def test_retry_while_slack_is_still_posting_does_not_send_again(self) -> None:
        retries: list[Any] = []

        def post_while_retried(**kwargs: Any) -> dict:
            retries.append(self._post())
            return {"ok": True}

        self.slack_client.chat_postMessage.side_effect = post_while_retried

        first = self._post()

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(retries[0].status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn("did not confirm", retries[0].json()["detail"])
        self.assertEqual(self.slack_client.chat_postMessage.call_count, 1)

    def test_request_that_loses_its_lease_during_member_lookup_does_not_send(self) -> None:
        competing: list[Any] = []
        lease_expired = False

        def slow_lookup(email: str) -> dict:
            nonlocal lease_expired
            if not lease_expired:
                lease_expired = True
                get_client().flushall()
                competing.append(self._post())
            return self._lookup_by_email(email)

        self.slack_client.users_lookupByEmail.side_effect = slow_lookup

        first = self._post()

        self.assertEqual(competing[0].status_code, status.HTTP_200_OK)
        self.assertEqual(first.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(self._sent_to(), ["U-by-email"])

    def test_a_lost_redis_reply_while_marking_the_send_lets_a_retry_send(self) -> None:
        original_execute = redis.client.Pipeline.execute
        reply_lost = False

        def execute(pipe: redis.client.Pipeline, *args: Any, **kwargs: Any) -> Any:
            nonlocal reply_lost
            marks_unconfirmed = any(
                (arg.decode() if isinstance(arg, bytes) else str(arg)).startswith("unconfirmed:")
                for command_args, _ in pipe.command_stack
                for arg in command_args
            )
            result = original_execute(pipe, *args, **kwargs)
            if marks_unconfirmed and not reply_lost:
                reply_lost = True
                raise redis.WatchError("A ConnectionError occurred while watching one or more keys")
            return result

        with patch.object(redis.client.Pipeline, "execute", execute):
            first = self._post()
            retry = self._post()

        self.assertEqual(first.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(retry.status_code, status.HTTP_200_OK)
        self.assertEqual(self.slack_client.chat_postMessage.call_count, 1)

    def test_a_send_whose_marker_was_lost_while_posting_is_not_sent_again(self) -> None:
        def post_while_marker_is_lost(**kwargs: Any) -> dict:
            get_client().flushall()
            return {"ok": True}

        self.slack_client.chat_postMessage.side_effect = post_while_marker_is_lost

        first = self._post()
        retry = self._post()

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(retry.json()["detail"], "The message was already sent.")
        self.assertEqual(self.slack_client.chat_postMessage.call_count, 1)

    def test_a_send_that_finishes_after_another_request_took_its_key_is_not_sent_again(self) -> None:
        def post_while_another_request_holds_the_key(**kwargs: Any) -> dict:
            client = get_client()
            keys = client.keys("workflows:slack_dm_team_member:*")
            assert keys
            for key in keys:
                client.set(key, "inflight:another-request")
            return {"ok": True}

        self.slack_client.chat_postMessage.side_effect = post_while_another_request_holds_the_key

        first = self._post()
        retry = self._post()

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(retry.json()["detail"], "The message was already sent.")
        self.assertEqual(self.slack_client.chat_postMessage.call_count, 1)

    def test_a_refused_send_keeps_the_marker_of_a_request_that_took_over_its_key(self) -> None:
        takeover: list[Any] = []
        marker_lost = False

        def post(**kwargs: Any) -> dict:
            nonlocal marker_lost
            if not marker_lost:
                marker_lost = True
                get_client().flushall()
                takeover.append(self._post())
                raise _slack_error("channel_not_found")
            raise _slack_error("internal_error")

        self.slack_client.chat_postMessage.side_effect = post

        refused = self._post()
        retry = self._post()

        self.assertIn("did not confirm", takeover[0].json()["detail"])
        self.assertIn("channel_not_found", refused.json()["detail"])
        self.assertIn("did not confirm", retry.json()["detail"])
        self.assertEqual(self.slack_client.chat_postMessage.call_count, 2)

    def test_blank_recipient_skips_the_step(self) -> None:
        response = self._post(recipient="  ")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["outcome"], "skipped")
        self.slack_client.chat_postMessage.assert_not_called()

    @parameterized.expand(
        [
            ("slack_internal_error", _slack_error("internal_error")),
            ("bare_http_503", _slack_error("", status_code=503)),
            ("socket_timeout", TimeoutError("timed out")),
        ]
    )
    def test_temporary_lookup_error_asks_for_a_retry_that_sends_once(self, _name: str, error: Exception) -> None:
        self.slack_client.users_lookupByEmail.side_effect = [error, {"ok": True, "user": {"id": "U-by-email"}}]
        before = _failures("lookup_unavailable")

        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
            failed = self._post()
        retried = self._post()

        self.assertEqual(failed.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(_failures("lookup_unavailable") - before, 1)
        failure = next(log for log in logs if log["event"] == "slack_dm_team_member_lookup_unavailable")
        self.assertEqual(failure["step_dispatch_key"], "run-1:dm:0")
        self.assertEqual(retried.status_code, status.HTTP_200_OK)
        self.assertEqual(self._sent_to(), ["U-by-email"])

    def test_failure_logs_name_the_workflow_step(self) -> None:
        self.slack_client.chat_postMessage.side_effect = _slack_error("internal_error")
        before = _failures("unconfirmed")

        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
            response = self._post(idempotency_key="run-7:assign_dm:2")

        self.assertEqual(response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertEqual(_failures("unconfirmed") - before, 1)
        failure = next(log for log in logs if log["event"] == "slack_dm_team_member_outcome_unknown")
        self.assertEqual(failure["step_dispatch_key"], "run-7:assign_dm:2")
        self.assertIn("hog_flow_id", failure)

    def test_retry_of_the_same_step_does_not_send_twice(self) -> None:
        first = self._post()
        retry = self._post()
        next_step = self._post(idempotency_key="run-1:dm:1")

        self.assertEqual([first.status_code, retry.status_code, next_step.status_code], [200, 200, 200])
        self.assertEqual(retry.json()["slack_user_id"], "U-by-email")
        self.assertEqual(self.slack_client.chat_postMessage.call_count, 2)

    def test_another_workflow_with_the_same_step_key_still_sends(self) -> None:
        first = self._post()
        other_workflow = self._post(hog_flow_id=str(uuid4()))

        self.assertEqual([first.json()["detail"], other_workflow.json()["detail"]], ["The message was sent."] * 2)
        self.assertEqual(self.slack_client.chat_postMessage.call_count, 2)

    @parameterized.expand(
        [
            ("slack_refused_so_retry_sends", _slack_error("channel_not_found"), "channel_not_found", 200, 2),
            (
                "rate_limited_so_retry_sends",
                _slack_error("ratelimited", headers={"Retry-After": "7"}),
                "again in 7 seconds",
                200,
                2,
            ),
            (
                "rate_limited_spelled_with_underscore_so_retry_sends",
                _slack_error("rate_limited", headers={"Retry-After": "7"}),
                "again in 7 seconds",
                200,
                2,
            ),
            (
                "throttled_without_an_error_code_so_retry_sends",
                _slack_error("", headers={"Retry-After": "7"}, status_code=429),
                "again in 7 seconds",
                200,
                2,
            ),
            (
                "throttled_with_a_body_that_is_not_an_object_so_retry_sends",
                _slack_error("", headers={"Retry-After": "7"}, status_code=429, data=[]),
                "again in 7 seconds",
                200,
                2,
            ),
            ("access_denied_so_retry_sends", _slack_error("access_denied"), "access_denied", 200, 2),
            ("network_policy_denied_so_retry_sends", _slack_error("accesslimited"), "accesslimited", 200, 2),
            ("truncated_request_so_retry_sends", _slack_error("request_timeout"), "request_timeout", 200, 2),
            (
                "workspace_message_limit_so_retry_sends",
                _slack_error("message_limit_exceeded"),
                "message_limit_exceeded",
                200,
                2,
            ),
            (
                "app_access_restricted_so_retry_sends",
                _slack_error("app_access_restricted"),
                "app_access_restricted",
                200,
                2,
            ),
            ("outcome_unknown_so_retry_stays_unknown", TimeoutError("read timed out"), "did not confirm", 422, 1),
            ("slack_internal_error_so_retry_stays_unknown", _slack_error("internal_error"), "did not confirm", 422, 1),
            (
                "slack_unavailable_so_retry_stays_unknown",
                _slack_error("service_unavailable"),
                "did not confirm",
                422,
                1,
            ),
            (
                "http_error_without_a_code_so_retry_stays_unknown",
                _slack_error("", status_code=502),
                "did not confirm",
                422,
                1,
            ),
            ("error_that_is_not_text_so_retry_stays_unknown", _slack_error(cast(str, 42)), "did not confirm", 422, 1),
            (
                "unreadable_ok_answer_so_retry_stays_unknown",
                _slack_error('Received a response in a non-JSON format: {"ok": tr'),
                "did not confirm",
                422,
                1,
            ),
            (
                "gateway_page_the_sdk_cannot_parse_so_retry_stays_unknown",
                _slack_error("Received a response in a non-JSON format: <html>Bad Gateway</html>", status_code=502),
                "did not confirm",
                422,
                1,
            ),
        ]
    )
    def test_failed_send_then_retry(
        self, _name: str, send_error: Exception, expected_error: str, retry_status: int, expected_sends: int
    ) -> None:
        self.slack_client.chat_postMessage.side_effect = [send_error, {"ok": True}]

        failed = self._post()
        retried = self._post()

        self.assertEqual(failed.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn(expected_error, failed.json()["detail"])
        self.assertEqual(retried.status_code, retry_status)
        self.assertEqual(self.slack_client.chat_postMessage.call_count, expected_sends)

    def test_text_longer_than_a_slack_section_after_escaping_is_sent_whole(self) -> None:
        text = " ".join(["Q&A"] * 750)

        response = self._post(text=text)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        sections = self.slack_client.chat_postMessage.call_args.kwargs["blocks"]
        self.assertTrue(all(len(block["text"]["text"]) <= 3000 for block in sections))
        self.assertEqual("".join(block["text"]["text"] for block in sections), text.replace("&", "&amp;"))

    def _member_of_another_organization(self) -> str:
        other = Organization.objects.create(name="Other")
        User.objects.create_and_join(other, "outsider@example.com", None)
        return "outsider@example.com"

    def _member_who_left(self) -> str:
        OrganizationMembership.objects.filter(user=self.member).delete()
        return "ada@example.com"

    def _member_without_project_access(self) -> str:
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="none"
        )
        return "ada@example.com"

    def _deactivated_member(self) -> str:
        self.member.is_active = False
        self.member.save(update_fields=["is_active"])
        return "ada@example.com"

    def _member_not_in_slack(self) -> str:
        self.slack_directory.clear()
        return "ada@example.com"

    def _two_members_with_email(self) -> str:
        legacy = User.objects.create_and_join(self.organization, "ada-legacy@example.com", None, first_name="Ada")
        User.objects.filter(id=legacy.id).update(email="Ada@example.com")
        return "ada@example.com"

    def _member_matching(self, **overrides: object) -> str:
        self.slack_client.users_info.side_effect = lambda user: _slack_member(user, **overrides)
        return "ada@example.com"

    @parameterized.expand(
        [
            ("member_of_another_organization", _member_of_another_organization, "not a member of this project"),
            ("member_who_left", _member_who_left, "not a member of this project"),
            ("deactivated_member", _deactivated_member, "not a member of this project"),
            ("member_without_project_access", _member_without_project_access, "not a member of this project"),
            ("not_an_email_or_id", lambda t: "Ada Lovelace", "not an email address or a PostHog user ID"),
            ("unicode_digits", lambda t: "²", "not an email address or a PostHog user ID"),
            ("email_shared_by_two_members", lambda t: t._two_members_with_email(), "More than one member"),
            ("no_slack_member_for_email", _member_not_in_slack, "could not find Ada"),
            ("email_matches_slack_connect_member", lambda t: t._member_matching(team_id="T-x"), "could not find Ada"),
            ("email_matches_guest", lambda t: t._member_matching(is_restricted=True), "could not find Ada"),
        ]
    )
    def test_undeliverable_recipient_fails_the_step(self, _name: str, arrange: Any, expected_error: str) -> None:
        response = self._post(recipient=arrange(self))

        self.assertEqual(response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn(expected_error, response.json()["detail"])
        self.slack_client.chat_postMessage.assert_not_called()

    def test_slack_integration_from_another_team_is_refused(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        foreign = Integration.objects.create(
            team=other_team, kind="slack", integration_id="T999", sensitive_config={"access_token": "xoxb-other"}
        )

        response = self._post(integration_id=foreign.id)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.slack_client.chat_postMessage.assert_not_called()
