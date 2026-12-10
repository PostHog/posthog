import json
from dataclasses import replace
from email.message import Message
from typing import Any, Literal, cast
from urllib.error import HTTPError, URLError

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import PropertyMock, patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import ConnectionErrorRetryHandler

from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership
from posthog.models.user_integration import UserIntegration
from posthog.slack.channels import MAX_HEADER_CHARS, MAX_SECTION_CHARS

from products.alerts_platform.backend.delivery.dispatch import deliver
from products.alerts_platform.backend.delivery.message import UNTRACKED_GROUPS_LABEL
from products.alerts_platform.backend.delivery.slack import (
    MAX_LINK_LINES,
    SLACK_EDIT_TIMEOUT_SECONDS,
    SLACK_MEMBER_LOOKUP_TIMEOUT_SECONDS,
    SLACK_SEND_TIMEOUT_SECONDS,
    SlackTransport,
    blocks_for,
    content_for,
)
from products.alerts_platform.backend.delivery.thread_store import NullThreadStore
from products.alerts_platform.backend.delivery.transport import (
    DeliveryAmbiguous,
    DeliveryError,
    DestinationMisconfigured,
    DestinationRefused,
    MessageHandle,
)
from products.alerts_platform.backend.facade.contracts import (
    SLACK_IMAGE_SLOT_BLOCK_ID,
    AlertDestinationData,
    AlertEventKind,
    EvaluationAnnouncement,
    MessageDetail,
    MessageImage,
    MessageLink,
    SlackMemberLookup,
    SlackMessageContent,
    SourceKind,
)
from products.alerts_platform.backend.temporal.workflows import DELIVERY_START_TO_CLOSE
from products.alerts_platform.backend.tests.delivery_messages import ALERT_URL, alert_message, announced_transition
from products.alerts_platform.backend.tests.recorded_metrics import recorded_metrics

MESSAGE = alert_message(
    headline="API errors is firing",
    details=(MessageDetail(label="Value", value="300"), MessageDetail(label="Threshold", value="above 100")),
)


def _raised_while_reading(answer: HTTPError) -> TimeoutError:
    try:
        try:
            raise answer
        except HTTPError:
            raise TimeoutError("The read operation timed out")
    except TimeoutError as error:
        return error


class TestSlackBlocks(SimpleTestCase):
    def test_the_headline_is_clipped_to_what_slack_accepts(self) -> None:
        message = alert_message(headline="x" * 400, details=())

        header = blocks_for(message)[0]
        assert len(header["text"]["text"]) <= MAX_HEADER_CHARS

    def test_every_detail_reaches_the_body(self) -> None:
        section = blocks_for(MESSAGE)[1]

        assert section["text"]["text"] == "*Value:* 300\n*Threshold:* above 100"

    def test_a_long_detail_keeps_the_body_inside_what_slack_accepts(self) -> None:
        message = alert_message(
            headline="API errors could not be checked",
            details=(
                MessageDetail(label="Error", value="x" * 5000),
                MessageDetail(label="Failed checks", value="3"),
            ),
        )

        section = blocks_for(message)[1]

        # Over the limit Slack rejects the send outright, so the alert reaches nobody. Clipping
        # the joined body instead would take the failure count out with the error.
        assert len(section["text"]["text"]) <= MAX_SECTION_CHARS
        assert "*Failed checks:* 3" in section["text"]["text"]

    def test_user_text_cannot_speak_as_slack_markup(self) -> None:
        message = replace(
            alert_message(
                headline="API errors could not be checked",
                details=(MessageDetail(label="Error", value="no column <!channel> in <http://x|table>"),),
                context=("Services: <!channel>",),
                rule_details=(MessageDetail(label="description", value="<!here> down"),),
            ),
            project=MessageLink(label="Prod <!channel>", url="https://app.example.com/project/2"),
        )

        blocks = blocks_for(message)
        body = blocks[1]["text"]["text"]
        context, project = (element["text"] for element in blocks[2]["elements"])

        assert "<!" not in body + context + project
        assert "*description:* &lt;!here&gt; down" in body
        assert blocks[1]["text"]["verbatim"] is True
        assert "&lt;!channel&gt;" in body
        assert context == "Services: &lt;!channel&gt;"
        assert project == "Project: <https://app.example.com/project/2|Prod &lt;!channel&gt;>"

    def test_a_url_under_a_url_label_is_a_link_and_all_text_stays_verbatim(self) -> None:
        message = alert_message(
            details=(MessageDetail(label="Service", value="https://evil.example.com/login"),),
            rule_details=(
                MessageDetail(label="dashboard_url", value="https://grafana.example.com/d/abc?a=1&viewPanel=2"),
                MessageDetail(label="wiki_url", value="https://x.example.com/ see wiki"),
                MessageDetail(label="runbook_url", value="https://x.example.com/|https://good.example.com"),
                MessageDetail(label="status_url", value="https://x.example.com/<!channel>"),
                MessageDetail(label="docs", value="https://docs.example.com/alerts"),
                MessageDetail(label="team", value="payments"),
            ),
        )

        text, links = blocks_for(message)[1:3]

        assert links["text"]["text"] == "*dashboard_url:* <https://grafana.example.com/d/abc?a=1&amp;viewPanel=2>"
        assert links["text"]["verbatim"] is True
        assert text["text"]["verbatim"] is True
        assert "*Service:* https://evil.example.com/login" in text["text"]["text"]
        assert "*docs:* https://docs.example.com/alerts" in text["text"]["text"]
        assert "*team:* payments" in text["text"]["text"]
        assert "&lt;!channel&gt;" in text["text"]["text"]
        assert "<!" not in text["text"]["text"] + links["text"]["text"]

    @parameterized.expand(
        [
            ("plain_http", "http://x.example.com/login"),
            ("bidi_override", "https://x.example.com/\u202egpj.exe"),
            ("zero_width_space", "https://x.example.com/\u200bpath"),
            ("userinfo_before_host", "https://good.example@evil.example/"),
            ("userinfo_with_password", "https://good.example:443@evil.example/"),
        ]
    )
    def test_a_url_label_value_that_is_not_plain_https_stays_plain_text(self, _name: str, value: str) -> None:
        message = alert_message(rule_details=(MessageDetail(label="dashboard_url", value=value),))

        blocks = blocks_for(message)

        assert not any("<http" in block.get("text", {}).get("text", "") for block in blocks)
        assert f"*dashboard_url:* {value}" in blocks[1]["text"]["text"]

    def test_a_source_detail_under_a_url_label_stays_plain_text(self) -> None:
        message = alert_message(details=(MessageDetail(label="source_url", value="https://evil.example.com/login"),))

        blocks = blocks_for(message)

        assert [block["type"] for block in blocks] == ["header", "section", "actions"]
        assert blocks[1]["text"]["text"] == "*source_url:* https://evil.example.com/login"

    def test_a_card_with_only_links_carries_no_empty_text_section(self) -> None:
        message = alert_message(rule_details=(MessageDetail(label="runbook_url", value="https://x.example.com/r"),))

        blocks = blocks_for(message)

        assert [block["type"] for block in blocks] == ["header", "section", "actions"]
        assert blocks[1]["text"]["text"] == "*runbook_url:* <https://x.example.com/r>"

    def test_a_long_url_under_a_long_label_is_still_a_link(self) -> None:
        label = "x" * 46 + "_url"
        url = "https://x.example.com/" + "a" * 400

        links = blocks_for(alert_message(rule_details=(MessageDetail(label=label, value=url),)))[1]

        assert links["text"]["text"] == f"*{label}:* <{url}>"

    @parameterized.expand([("with_its_own_url", MAX_LINK_LINES), ("that_repeats_the_first_link", 0)])
    def test_a_url_detail_past_the_link_limit_stays_as_plain_text(self, _name: str, last: int) -> None:
        details = tuple(
            MessageDetail(label=f"link_{i}_url", value=f"https://x.example.com/{i}")
            for i in (*range(MAX_LINK_LINES), last)
        )

        text, links = blocks_for(alert_message(rule_details=details))[1:3]

        assert len(links["text"]["text"].splitlines()) == MAX_LINK_LINES
        assert text["text"]["text"] == f"*link_{last}_url:* https://x.example.com/{last}"

    def test_escaped_links_stay_inside_what_slack_accepts(self) -> None:
        url = "https://grafana.example.com/d?" + "&".join(f"p{i}=1" for i in range(40))
        message = alert_message(rule_details=tuple(MessageDetail(label=f"link_{i}_url", value=url) for i in range(8)))

        text, links = blocks_for(message)[1:3]

        assert len(links["text"]["text"]) <= MAX_SECTION_CHARS
        assert links["text"]["text"].endswith(">")
        assert text["text"]["verbatim"] is True
        assert "*link_7_url:*" in text["text"]["text"]

    def test_escaped_context_stays_inside_what_slack_accepts(self) -> None:
        message = alert_message(context=("&" * 300,) * 3)

        context = blocks_for(message)[-2]["elements"][0]["text"]

        assert len(context) <= 3000

    def test_a_message_without_details_carries_no_empty_section(self) -> None:
        blocks = blocks_for(alert_message(headline="API errors is resolved", details=()))

        assert [block["type"] for block in blocks] == ["header", "actions"]
        assert blocks[1]["elements"][0]["url"] == ALERT_URL

    def test_a_source_image_sits_above_the_buttons(self) -> None:
        # The state line a resolve adds goes above the last block, so the buttons have to stay last.
        message = alert_message(
            context=("Insight: Signups",),
            image=MessageImage(url="https://app.example.com/chart.png", alt_text="Insight chart"),
        )

        blocks = blocks_for(message)

        assert [block["type"] for block in blocks] == ["header", "context", "image", "actions"]
        assert blocks[2] == {
            "type": "image",
            "image_url": "https://app.example.com/chart.png",
            "alt_text": "Insight chart",
        }

    def test_a_source_slack_element_follows_the_buttons_in_their_block(self) -> None:
        menu = {"type": "static_select", "action_id": "snooze"}

        actions = blocks_for(replace(alert_message(), slack_elements=(menu,)))[-1]

        assert [element["type"] for element in actions["elements"]] == ["button", menu["type"]]
        assert actions["elements"][-1] is menu

    def test_the_source_data_link_comes_before_the_alert_link(self) -> None:
        data_url = "https://app.example.com/project/1/logs"
        message = alert_message(data_link=MessageLink(label="View logs", url=data_url))

        buttons = blocks_for(message)[-1]["elements"]

        assert [(button["text"]["text"], button["url"]) for button in buttons] == [
            ("View logs", data_url),
            ("View alert", ALERT_URL),
        ]


class TestSlackTransport(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T-1", config={})
        self.target = cast(
            AlertDestinationData,
            {"type": "slack", "slack_workspace_id": self.integration.id, "slack_channel_id": "C-ENG"},
        )

    def _send(self, **overrides: Any) -> Any:
        with patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as slack_integration:
            slack_integration.return_value.client.chat_postMessage.return_value = {"ts": "1700000000.1"}
            handle = SlackTransport().deliver(
                team_id=overrides.pop("team_id", self.team.id),
                target=overrides.pop("target", self.target),
                message=overrides.pop("message", MESSAGE),
                **overrides,
            )
        return handle, slack_integration.return_value.client.chat_postMessage

    def test_an_opening_send_returns_the_handle_and_content_a_later_edit_needs(self) -> None:
        handle, post = self._send()

        assert handle.external_ref == {"channel": "C-ENG", "ts": "1700000000.1"}
        assert handle.root_content == {"blocks": blocks_for(MESSAGE), "text": post.call_args.kwargs["text"]}
        assert post.call_args.kwargs["thread_ts"] is None

    @parameterized.expand(
        [("a_resolve", AlertEventKind.RESOLVED, True), ("a_repeat_firing", AlertEventKind.FIRING, True)]
    )
    def test_a_reply_goes_into_the_thread_it_names_and_keeps_no_content(
        self, _name: str, kind: AlertEventKind, broadcast: bool
    ) -> None:
        handle, post = self._send(
            in_reply_to=MessageHandle(external_ref={"channel": "C-ENG", "ts": "1699999999.9"}),
            message=alert_message(transition=announced_transition(kind=kind)),
        )

        assert post.call_args.kwargs["thread_ts"] == "1699999999.9"
        assert post.call_args.kwargs["reply_broadcast"] is broadcast
        assert handle.root_content is None

    def test_an_edit_keeps_the_opening_content_and_adds_the_state_above_the_buttons(self) -> None:
        opening = blocks_for(MESSAGE)
        root = MessageHandle(
            external_ref={"channel": "C-ENG", "ts": "1700000000.1"},
            root_content={"blocks": opening, "text": "API errors is firing"},
        )

        with patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as slack_integration:
            SlackTransport().edit_root(
                team_id=self.team.id, target=self.target, root=root, state_line="Resolved as of 14:32 UTC"
            )
        update = slack_integration.return_value.client.chat_update

        assert update.call_args.kwargs["channel"] == "C-ENG"
        assert update.call_args.kwargs["ts"] == "1700000000.1"
        assert update.call_args.kwargs["text"] == "API errors is firing (Resolved as of 14:32 UTC)"
        blocks = update.call_args.kwargs["blocks"]
        assert [*blocks[:-2], blocks[-1]] == opening
        assert blocks[-2] == {"type": "context", "elements": [{"type": "mrkdwn", "text": "Resolved as of 14:32 UTC"}]}

    def test_a_workspace_another_team_owns_is_refused(self) -> None:
        # An unscoped lookup finds the integration by id alone and sends into it.
        with pytest.raises(DestinationMisconfigured):
            self._send(team_id=self.team.id + 1)

    @parameterized.expand(
        [
            ("not_in_channel", True),
            ("account_inactive", True),
            ("invalid_auth", True),
            ("token_revoked", True),
            ("is_archived", True),
            ("channel_not_found", True),
            ("missing_scope", False),
            ("ratelimited", False),
            ("internal_error", False),
        ]
    )
    def test_a_refusal_from_slack_becomes_a_delivery_error(self, code: str, misconfigured: bool) -> None:
        with patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as slack_integration:
            slack_integration.return_value.client.chat_postMessage.side_effect = SlackApiError(code, {"error": code})
            with pytest.raises(DeliveryError) as refused:
                SlackTransport().deliver(team_id=self.team.id, target=self.target, message=MESSAGE)

        assert isinstance(refused.value, DestinationMisconfigured) is misconfigured
        assert isinstance(refused.value, DestinationRefused) is misconfigured

    @parameterized.expand(
        [
            ("not_in_channel", True, "misconfigured", "The PostHog app is not in this channel."),
            ("account_inactive", True, "misconfigured", "The Slack connection is no longer active."),
            ("ratelimited", False, "failed", None),
            ("internal_error", False, "failed", None),
        ]
    )
    def test_the_alert_creator_hears_only_about_a_refusal_they_can_fix(
        self, code: str, noticed: bool, outcome: str, explanation: str | None
    ) -> None:
        announcement = EvaluationAnnouncement(
            source=SourceKind.LOGS,
            configuration_id="cfg-1",
            alert_name="API errors",
            consecutive_failures=0,
            transitions=(announced_transition(),),
        )
        with (
            patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as slack_integration,
            patch("products.alerts_platform.backend.delivery.dispatch.record_delivery"),
            patch("products.alerts_platform.backend.delivery.dispatch.notify_refused") as notified,
            recorded_metrics() as metrics,
        ):
            slack_integration.return_value.client.chat_postMessage.side_effect = SlackApiError(code, {"error": code})
            with pytest.raises(DeliveryError):
                deliver(
                    transport=SlackTransport(),
                    thread_store=NullThreadStore(),
                    team_id=self.team.id,
                    configuration_id="cfg-1",
                    evaluation_key="eval-1",
                    target=self.target,
                    destination_id="destination-1",
                    announcement=announcement,
                )

        assert [m.attributes["outcome"] for m in metrics if m.name == "alerts_platform_deliveries_total"] == [outcome]
        assert notified.call_count == (1 if noticed else 0)
        if noticed:
            refusal = notified.call_args.kwargs["refusal"]
            assert notified.call_args.kwargs["destination"] == "C-ENG"
            # The code stays in the text, so the worker's logs can still be searched for it.
            assert str(refusal) == f"Slack refused the message: {code}. {explanation}"
            assert "URL" not in refusal.remedy

    def test_a_message_whose_image_slack_cannot_fetch_goes_again_without_it(self) -> None:
        message = alert_message(image=MessageImage(url="https://app.example.com/chart.png", alt_text="Insight chart"))
        with patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as slack_integration:
            post = slack_integration.return_value.client.chat_postMessage
            post.side_effect = [SlackApiError("invalid_blocks", {"error": "invalid_blocks"}), {"ts": "1700000000.1"}]
            handle = SlackTransport().deliver(team_id=self.team.id, target=self.target, message=message)

        assert post.call_count == 2
        assert "image" not in [block["type"] for block in post.call_args.kwargs["blocks"]]
        # An edit restates what was posted, so it never names the image again.
        assert handle is not None and handle.root_content is not None
        assert handle.root_content["blocks"] == post.call_args.kwargs["blocks"]

    @parameterized.expand(
        [
            ("linked", True, True, "T-1", None, False, "<@UASSIGNED>"),
            ("verified_email", False, True, "T-1", None, False, "<@UASSIGNED>"),
            ("external_slack_member", False, True, "T-OTHER", None, False, "Example assignee"),
            ("unverified_email", False, False, "T-1", None, False, "Example assignee"),
            ("missing_scope", False, True, "T-1", "missing_scope", False, "Example assignee"),
            ("former_member", True, True, "T-1", None, True, "Example assignee"),
        ]
    )
    @override_settings(EMAIL_ENABLED=True, EMAIL_HOST="smtp.example.com")
    def test_slack_mentions_resolve_in_the_destination_workspace(
        self,
        _name: str,
        linked: bool,
        verified: bool,
        member_workspace: str,
        error: str | None,
        former_member: bool,
        expected: str,
    ) -> None:
        user = self._create_user("assignee@example.com", is_email_verified=verified)
        if linked:
            UserIntegration.objects.create(
                user=user, kind="slack", integration_id="UASSIGNED", config={"slack_team_id": "T-1"}
            )
        UserIntegration.objects.create(
            user=user, kind="slack", integration_id="UOTHER", config={"slack_team_id": "T-OTHER"}
        )
        if former_member:
            OrganizationMembership.objects.filter(organization=self.organization, user=user).delete()

        def render(*, lookup_slack_member: SlackMemberLookup, **_: Any) -> SlackMessageContent:
            member_id = lookup_slack_member(user.id)
            text = f"<@{member_id}>" if member_id else "Example assignee"
            return SlackMessageContent(
                text="Assigned", blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
            )

        with (
            patch("posthog.models.integration.slack.SlackIntegration.client", new_callable=PropertyMock) as client,
            patch("products.alerts_platform.backend.delivery.slack.slack_renderer_for", return_value=render),
        ):
            slack = client.return_value
            slack.chat_postMessage.return_value = {"ts": "1700000000.1"}
            member = {"user": {"team_id": member_workspace, "id": "UASSIGNED"}}
            slack.users_info.return_value = member
            slack.users_lookupByEmail.return_value = member
            if error is not None:
                slack.users_lookupByEmail.side_effect = SlackApiError(error, {"error": error})

            SlackTransport().deliver(team_id=self.team.id, target=self.target, message=MESSAGE)

        assert slack.chat_postMessage.call_args.kwargs["blocks"][0]["text"]["text"] == expected
        if former_member or not verified:
            slack.users_info.assert_not_called()
            slack.users_lookupByEmail.assert_not_called()
        elif linked:
            slack.users_info.assert_called_once_with(user="UASSIGNED")
            slack.users_lookupByEmail.assert_not_called()
        else:
            slack.users_info.assert_not_called()
            slack.users_lookupByEmail.assert_called_once_with(email="assignee@example.com")

    def test_delivery_client_timeout_below_activity(self) -> None:
        self.integration.sensitive_config = {"access_token": "xoxb-not-a-real-token"}
        self.integration.save()
        captured: dict[str, Any] = {}

        def capture_post(slack: Any, *_args: Any, **_kwargs: Any) -> dict[str, str]:
            captured["send"] = slack
            return {"ts": "1700000000.1"}

        def capture_update(slack: Any, *_args: Any, **_kwargs: Any) -> None:
            captured["edit"] = slack

        with (
            patch("products.alerts_platform.backend.delivery.slack.post_message", side_effect=capture_post),
            patch("products.alerts_platform.backend.delivery.slack.update_message", side_effect=capture_update),
        ):
            root = SlackTransport().deliver(team_id=self.team.id, target=self.target, message=MESSAGE)
            assert root is not None
            SlackTransport().edit_root(team_id=self.team.id, target=self.target, root=root, state_line="Resolved")

        send, edit = captured["send"].client, captured["edit"].client
        assert send.timeout == SLACK_SEND_TIMEOUT_SECONDS
        assert edit.timeout == SLACK_EDIT_TIMEOUT_SECONDS
        for client in (send, edit):
            # It resends after a connection error, which can post the message twice.
            assert not any(isinstance(handler, ConnectionErrorRetryHandler) for handler in client.retry_handlers)
            # The egress observability handler stays.
            assert client.retry_handlers
        assert (
            SLACK_MEMBER_LOOKUP_TIMEOUT_SECONDS + SLACK_SEND_TIMEOUT_SECONDS + SLACK_EDIT_TIMEOUT_SECONDS
            < DELIVERY_START_TO_CLOSE.total_seconds()
        )

    @parameterized.expand(
        [
            ("read_timeout", TimeoutError("timed out"), True),
            ("dropped_after_send", ConnectionResetError("Connection reset by peer"), True),
            ("connect_timeout", URLError(TimeoutError("timed out")), False),
            ("rate_limit_body_read_timeout", _raised_while_reading(HTTPError("u", 429, "", Message(), None)), False),
        ]
    )
    def test_post_timeout_is_ambiguous(self, _name: str, error: Exception, ambiguous: bool) -> None:
        with patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as slack_integration:
            slack_integration.return_value.client.chat_postMessage.side_effect = error
            with pytest.raises(Exception) as raised:
                SlackTransport().deliver(team_id=self.team.id, target=self.target, message=MESSAGE)

        assert isinstance(raised.value, DeliveryAmbiguous) is ambiguous

    def test_a_slack_refusal_is_not_ambiguous(self) -> None:
        with patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as slack_integration:
            error = SlackApiError("internal_error", {"error": "internal_error"})
            slack_integration.return_value.client.chat_postMessage.side_effect = error
            with pytest.raises(DeliveryError) as raised:
                SlackTransport().deliver(team_id=self.team.id, target=self.target, message=MESSAGE)

        assert not isinstance(raised.value, DeliveryAmbiguous)

    def test_a_destination_missing_its_channel_is_refused(self) -> None:
        target = cast(AlertDestinationData, {"type": "slack", "slack_workspace_id": self.integration.id})

        with pytest.raises(DeliveryError):
            self._send(target=target)


class TestSlackAttachmentTransport(SimpleTestCase):
    @parameterized.expand(
        [(None, None), (None, "none"), ("send", None), ("send", "none"), ("edit", None), ("edit", "none")]
    )
    def test_attachments_survive_send_retry_and_state_update(
        self, refuse_image: Literal["send", "edit"] | None, parse: Literal["none"] | None
    ) -> None:
        image = {"type": "image", "image_url": "https://example.com/chart.png", "alt_text": "Chart"}
        actions = {
            "type": "actions",
            "elements": [
                {"type": "button", "url": "https://example.com", "text": {"type": "plain_text", "text": "View"}}
            ],
        }
        metadata = {
            "color": "#D97706",
            "blocks": [{"type": "section", "text": {"type": "plain_text", "text": "Limit exceeded"}}],
        }
        content = SlackMessageContent(
            text="", blocks=[], attachments=[metadata, {"blocks": [image, actions]}], parse=parse
        )
        target = cast(AlertDestinationData, {"type": "slack", "slack_workspace_id": 1, "slack_channel_id": "C-SAMPLE"})
        with (
            patch("products.alerts_platform.backend.delivery.slack.slack_renderer_for") as renderer,
            patch.object(SlackTransport, "_integration"),
            patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as integration,
        ):
            renderer.return_value.return_value = content
            post = integration.return_value.client.chat_postMessage
            responses: list[Any] = [{"ts": "1700000000.1"}]
            if refuse_image == "send":
                responses.insert(0, SlackApiError("invalid_blocks", {"error": "invalid_blocks"}))
            post.side_effect = responses
            if refuse_image == "edit":
                integration.return_value.client.chat_update.side_effect = [
                    SlackApiError("invalid_blocks", {"error": "invalid_blocks"}),
                    {},
                ]
            transport = SlackTransport()
            handle = transport.deliver(team_id=1, target=target, message=MESSAGE)
            assert handle is not None
            sent = post.call_args.kwargs["attachments"]
            assert sent[0] == metadata
            assert sent[1]["blocks"][-1] == actions
            assert any(block["type"] == "image" for block in sent[1]["blocks"]) is (refuse_image != "send")
            transport.edit_root(team_id=1, target=target, root=handle, state_line="Resolved")
            update = integration.return_value.client.chat_update.call_args.kwargs
            updated = update["attachments"]
            assert updated[0] == metadata
            assert updated[1]["blocks"][-1] == actions
            assert updated[1]["blocks"][-2]["elements"][0]["text"] == "Resolved"
            # The card is the attachment, so the edit must not promote the stand-in below.
            assert update["blocks"] == []
            requests = [*post.call_args_list, *integration.return_value.client.chat_update.call_args_list]
            for request in requests:
                assert ("parse" in request.kwargs) is (parse is not None)
                assert request.kwargs.get("parse") == parse
            assert handle.root_content is not None
            assert ("parse" in handle.root_content) is (parse is not None)
            assert handle.root_content.get("parse") == parse
            assert handle.root_content["attachments"] == sent
            # A reader from before attachments existed edits `blocks` and indexes its last element,
            # so an attachment card leaves it something to work on rather than an empty list.
            assert handle.root_content["blocks"]
            assert content.attachments[1]["blocks"] == [image, actions]


class TestSlackLateImage(SimpleTestCase):
    @parameterized.expand(
        [
            ("into_its_slot", "divider", None, True),
            ("without_a_slot", None, None, False),
            ("already_holding_one", "image", None, False),
            ("refused_by_slack", "divider", "invalid_blocks", False),
        ]
    )
    def test_a_late_image_replaces_the_opening_message_placeholder(
        self, _name: str, slot: str | None, refusal: str | None, edited: bool
    ) -> None:
        placeholder = {"type": slot or "divider", **({"block_id": SLACK_IMAGE_SLOT_BLOCK_ID} if slot else {})}
        actions = {"type": "actions", "elements": []}
        root = MessageHandle(
            external_ref={"channel": "C-SAMPLE", "ts": "1700000000.1"},
            root_content={"text": "Fired", "blocks": [], "attachments": [{"blocks": [placeholder, actions]}]},
        )
        target = cast(AlertDestinationData, {"type": "slack", "slack_workspace_id": 1, "slack_channel_id": "C-SAMPLE"})
        image = MessageImage(url="https://example.com/chart.png", alt_text="Chart")
        with (
            patch.object(SlackTransport, "_integration"),
            patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as integration,
        ):
            update = integration.return_value.client.chat_update
            if refusal:
                update.side_effect = SlackApiError(refusal, {"error": refusal})

            def add() -> dict[str, Any] | None:
                return SlackTransport().add_root_image(
                    team_id=1, target=target, root=root, image=image, state_line="Still firing"
                )

            if refusal:
                with pytest.raises(DeliveryError):
                    add()
                assert update.call_count == 1
                return
            content = add()
        if not edited:
            assert content == (root.root_content if slot else None)
            update.assert_not_called()
            return
        slotted = {"type": "image", "image_url": image.url, "alt_text": "Chart", "block_id": SLACK_IMAGE_SLOT_BLOCK_ID}
        assert content == {"text": "Fired", "blocks": [], "attachments": [{"blocks": [slotted, actions]}]}
        sent = update.call_args.kwargs["attachments"][0]["blocks"]
        assert sent[0] == slotted
        assert sent[-2]["elements"][0]["text"] == "Still firing"


class TestSourceRendererKeepsGroupLimitNotice(SimpleTestCase):
    @parameterized.expand(
        [
            # The renderer contract promises neither an attachment nor a trailing action row, and
            # the notice is the only sign that the alert stopped at its group limit.
            ("an_attachment", False, False, True),
            ("blocks_alone", True, False, True),
            ("blocks_without_an_action_row", True, True, True),
            ("source_owned_attachment", False, False, False),
            ("source_owned_blocks", True, False, False),
        ]
    )
    def test_rule_metadata_and_group_limit_survive_any_renderer_shape(
        self, _name: str, blocks_only: bool, without_actions: bool, include_platform_context: bool
    ) -> None:
        rendered: list[dict[str, Any]] = [{"type": "divider"}]
        if not without_actions:
            rendered.append({"type": "actions", "elements": []})
        content = (
            SlackMessageContent(text="Alert", blocks=rendered, parse="none")
            if blocks_only
            else SlackMessageContent(text="Alert", blocks=[], attachments=[{"blocks": rendered}], parse="none")
        )
        content = replace(content, include_platform_context=include_platform_context)
        message = replace(
            MESSAGE,
            details=(
                MessageDetail(label="Value", value="300"),
                MessageDetail(label=UNTRACKED_GROUPS_LABEL, value="2 more groups not tracked"),
            ),
            rule_details=(
                MessageDetail(label="runbook_url", value="https://x.example.com/r"),
                MessageDetail(label="team", value="payments"),
            ),
        )
        with patch("products.alerts_platform.backend.delivery.slack.slack_renderer_for") as renderer:
            renderer.return_value.return_value = content
            result = content_for(team_id=1, message=message)
        assert result.parse == "none"
        blocks = result.blocks if blocks_only else result.attachments[0]["blocks"]
        assert "2 more groups not tracked" in str(blocks)
        if not include_platform_context:
            assert "payments" not in str(blocks)
            assert "runbook_url" not in str(blocks)
            assert blocks[-1]["type"] == "actions"
            return
        assert "*team:* payments" in str(blocks)
        notice = next(block for block in blocks if "*team:* payments" in block.get("text", {}).get("text", ""))
        assert notice["text"]["verbatim"] is True
        assert "*Value:*" not in str(blocks)
        links = blocks[blocks.index(notice) + 1]
        assert links["text"]["text"] == "*runbook_url:* <https://x.example.com/r>"
        assert blocks[-1 if without_actions else -2] is links
        # Above the buttons when there are buttons, so the notice is never read as one of them.
        assert blocks[-1]["type"] == ("section" if without_actions else "actions")

    def test_source_owned_layout_survives_root_edits_without_generic_context(self) -> None:
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "plain_text", "text": "Example issue"}},
            {"type": "context", "elements": [{"type": "plain_text", "text": "Active · High"}]},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "View alert"},
                        "url": "https://example.com/alert",
                    }
                ],
            },
        ]
        content = SlackMessageContent(text="Example issue", blocks=blocks, parse="none", include_platform_context=False)
        message = replace(MESSAGE, rule_details=(MessageDetail(label="purpose", value="Example rule label"),))
        target = cast(AlertDestinationData, {"type": "slack", "slack_workspace_id": 1, "slack_channel_id": "C-SAMPLE"})
        with (
            patch("products.alerts_platform.backend.delivery.slack.slack_renderer_for") as renderer,
            patch.object(SlackTransport, "_integration"),
            patch("products.alerts_platform.backend.delivery.slack.SlackIntegration") as integration,
        ):
            renderer.return_value.return_value = content
            integration.return_value.client.chat_postMessage.return_value = {"ts": "1700000000.1"}
            transport = SlackTransport()
            handle = transport.deliver(team_id=1, target=target, message=message)
            assert handle is not None
            assert handle.root_content is not None
            stored_root = MessageHandle(
                external_ref=handle.external_ref, root_content=json.loads(json.dumps(handle.root_content))
            )

            transport.edit_root(team_id=1, target=target, root=stored_root, state_line="Still firing")

        posted = integration.return_value.client.chat_postMessage.call_args.kwargs
        edited = integration.return_value.client.chat_update.call_args.kwargs
        assert posted["blocks"] == blocks
        assert edited["blocks"] == posted["blocks"]
        assert edited["text"] == posted["text"] == "Example issue"
        assert edited["parse"] == "none"
        assert handle.root_content["include_platform_context"] is False
