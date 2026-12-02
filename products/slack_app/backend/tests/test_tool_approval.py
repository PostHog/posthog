import json
import dataclasses
from typing import Any

from unittest.mock import MagicMock, patch

from django.apps import apps
from django.core.cache import cache
from django.test import TestCase, override_settings

from parameterized import parameterized
from rest_framework.test import APIClient

from posthog.models.integration import Integration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.mcp_store.backend.facade.contracts import ToolApprovalRequest
from products.slack_app.backend.logic.mcp_tool_approval import request_mcp_tool_approval
from products.slack_app.backend.logic.tool_approval import ALLOW_ONCE_ACTION_ID, ALWAYS_ALLOW_ACTION_ID, DENY_ACTION_ID
from products.slack_app.backend.models import SlackThreadTaskMapping
from products.slack_app.backend.tests.helpers import sign_slack_request

APPROVAL = "products.slack_app.backend.logic.tool_approval"
MCP_APPROVAL = "products.slack_app.backend.logic.mcp_tool_approval"


@override_settings(DEBUG=True)
class TestToolApproval(TestCase):
    signing_secret = "posthog-code-test-secret"
    slack_team_id = "T12345"
    channel = "C001"
    thread_ts = "1000.0000"

    def setUp(self) -> None:
        cache.clear()
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.owner = User.objects.create(email="owner@example.com", distinct_id="user-owner")
        OrganizationMembership.objects.create(user=self.owner, organization=self.organization)
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id=self.slack_team_id,
            sensitive_config={"access_token": "xoxb-test"},
        )
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        self.task = Task.objects.create(
            team=self.team,
            title="Close the stale Linear issues",
            description="desc",
            origin_product=Task.OriginProduct.SLACK,
            created_by=self.owner,
        )
        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=self.integration,
            slack_workspace_id=self.slack_team_id,
            channel=self.channel,
            thread_ts=self.thread_ts,
            task=self.task,
            task_run=TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS),
            mentioning_slack_user_id="U_OWNER",
        )

    def _request(self, *, can_always_allow: bool = True) -> ToolApprovalRequest:
        return ToolApprovalRequest(
            team_id=self.team.id,
            user_id=self.owner.id,
            sandbox_task_id=str(self.task.id),
            installation_id="installation-1",
            server_name="Linear",
            tool_name="close_issue",
            arguments={"issue": "ENG-1"},
            call_fingerprint="fingerprint-1",
            can_always_allow=can_always_allow,
        )

    def _ask(self, request: ToolApprovalRequest, *, flag_on: bool = True) -> tuple[bool, MagicMock]:
        with (
            patch(f"{APPROVAL}.is_slack_app_tool_approval_enabled", return_value=flag_on),
            patch(f"{APPROVAL}.lookup_slack_user_id_by_email", return_value="U_OWNER"),
            patch(f"{APPROVAL}.SlackIntegration") as slack_cls,
            patch(f"{APPROVAL}.capture_slack_event"),
        ):
            asked = request_mcp_tool_approval(request)
        return asked, slack_cls.return_value.client.chat_postEphemeral

    @parameterized.expand(
        [
            ("flag_on", True, True, [ALLOW_ONCE_ACTION_ID, ALWAYS_ALLOW_ACTION_ID, DENY_ACTION_ID]),
            ("borrowed_connection", True, False, [ALLOW_ONCE_ACTION_ID, DENY_ACTION_ID]),
            ("flag_off", False, True, None),
        ]
    )
    def test_request_goes_privately_to_the_task_owner_once_per_call(
        self, _name: str, flag_on: bool, can_always_allow: bool, buttons: list[str] | None
    ) -> None:
        request = self._request(can_always_allow=can_always_allow)

        asked, post = self._ask(request, flag_on=flag_on)
        asked_again, post_again = self._ask(request, flag_on=flag_on)

        assert asked is asked_again is (buttons is not None)
        post_again.assert_not_called()
        if buttons is None:
            post.assert_not_called()
            return
        sent = post.call_args.kwargs
        assert (sent["channel"], sent["user"], sent["thread_ts"]) == (self.channel, "U_OWNER", self.thread_ts)
        assert [button["action_id"] for button in sent["blocks"][-1]["elements"]] == buttons
        assert "ENG-1" in json.dumps(sent["blocks"])

    def test_a_failed_post_lets_the_next_call_ask_again(self) -> None:
        request = self._request()
        with (
            patch(f"{APPROVAL}.is_slack_app_tool_approval_enabled", return_value=True),
            patch(f"{APPROVAL}.lookup_slack_user_id_by_email", return_value="U_OWNER"),
            patch(f"{APPROVAL}.SlackIntegration") as slack_cls,
            patch(f"{APPROVAL}.capture_slack_event"),
        ):
            post = slack_cls.return_value.client.chat_postEphemeral
            post.side_effect = [TimeoutError("slack timed out"), {"ok": True}]
            with self.assertRaises(TimeoutError):
                request_mcp_tool_approval(request)
            asked = request_mcp_tool_approval(request)

        assert asked is True
        assert post.call_count == 2

    def test_changing_arguments_cannot_flood_the_thread(self) -> None:
        results = [
            self._ask(dataclasses.replace(self._request(), call_fingerprint=f"fingerprint-{i}"))[0] for i in range(7)
        ]

        assert results == [True] * 5 + [False] * 2

    def _button_value(self, request: ToolApprovalRequest, action_id: str) -> str:
        _, post = self._ask(request)
        return next(b for b in post.call_args.kwargs["blocks"][-1]["elements"] if b["action_id"] == action_id)["value"]

    def _click(self, value: str, action_id: str, slack_user_id: str) -> Any:
        payload = {
            "type": "block_actions",
            "team": {"id": self.slack_team_id},
            "user": {"id": slack_user_id},
            "response_url": "https://example.com/slack-response",
            "container": {"type": "message", "channel_id": self.channel, "message_ts": "1005.0000"},
            "actions": [{"action_id": action_id, "block_id": "approval", "value": value}],
        }
        body = f"payload={json.dumps(payload)}"
        signed = sign_slack_request(body.encode(), self.signing_secret)
        return APIClient().post(
            "/slack/interactivity-callback/",
            data=body,
            content_type="application/x-www-form-urlencoded",
            headers={"x-slack-signature": signed.signature, "x-slack-request-timestamp": signed.timestamp},
        )

    @parameterized.expand(
        [
            ("allow_once", ALLOW_ONCE_ACTION_ID, "U_OWNER", "owner@example.com", True, "once"),
            ("deny", DENY_ACTION_ID, "U_OWNER", "owner@example.com", False, "denied"),
            ("someone_else", ALLOW_ONCE_ACTION_ID, "U_OTHER", "owner@example.com", False, None),
            # The asked Slack account now resolves to another PostHog user, whose connection the call does not use.
            ("relinked_account", ALLOW_ONCE_ACTION_ID, "U_OWNER", "other@example.com", False, None),
        ]
    )
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_only_the_asked_person_answers_and_the_answer_reaches_the_agent(
        self,
        _name: str,
        action_id: str,
        clicker: str,
        clicker_email: str,
        granted: bool,
        reply_says: str | None,
        api_slack_cls: MagicMock,
    ) -> None:
        other = User.objects.create(email="other@example.com", distinct_id="user-other")
        OrganizationMembership.objects.create(user=other, organization=self.organization)
        api_slack_cls.slack_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}
        api_slack_cls.return_value.client.chat_postMessage.return_value = {"ts": "1006.0000"}
        request = self._request()
        value = self._button_value(request, action_id)

        with (
            patch(
                "products.slack_app.backend.api.get_slack_user_info",
                return_value={"user": {"profile": {"email": clicker_email}}},
            ),
            patch(f"{MCP_APPROVAL}.grant_tool_call_once") as grant,
            patch("products.slack_app.backend.api._start_mention_workflow") as start,
            patch("products.slack_app.backend.services.inbox_interactivity.post_response_url"),
        ):
            first = self._click(value, action_id, clicker)
            second = self._click(value, action_id, clicker)

        assert first.status_code == second.status_code == 200
        assert [c.args[0] for c in grant.call_args_list] == ([request] if granted else [])
        if reply_says is None:
            start.assert_not_called()
            return
        start.assert_called_once()
        event = start.call_args.args[0]
        assert (event["user"], event["thread_ts"], event["ts"]) == ("U_OWNER", self.thread_ts, "1006.0000")
        assert reply_says in event["text"] and "close_issue" in event["text"]
        assert start.call_args.kwargs["posthog_user"] == self.owner
