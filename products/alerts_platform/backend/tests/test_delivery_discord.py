from typing import cast

import pytest

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.security.pinned_requests import SSRFBlockedError
from posthog.security.url_validation import UNRESOLVED_HOST_REASON

from products.alerts_platform.backend.delivery.discord import MAX_CONTENT_CHARS, DiscordTransport, content_for
from products.alerts_platform.backend.delivery.transport import DeliveryError, DestinationRefused
from products.alerts_platform.backend.facade.contracts import AlertDestinationData, MessageDetail, MessageLink
from products.alerts_platform.backend.tests.delivery_messages import ALERT_URL, alert_message, pinned_post


class TestDiscordMessage(SimpleTestCase):
    def test_user_text_can_neither_ping_nor_disguise_a_link(self) -> None:
        message = alert_message(
            headline="@everyone [Checkout](https://evil.example) is firing",
            details=(
                MessageDetail(label="Threshold", value="> 300"),
                MessageDetail(label="Error", value="bad query\n# not a heading"),
            ),
            context=("Services: [api](https://evil.example)",),
            data_link=MessageLink(
                label="View logs", url="https://app.example.com/project/1/logs?serviceNames=%5B%22checkout%22%5D"
            ),
        )

        body = DiscordTransport().body_for(message)

        assert body == {
            "content": "**\U0001f534 @everyone \\[Checkout\\](https://evil.example) is firing**\n\n"
            "**Threshold:** \\> 300\n**Error:** bad query\n\\# not a heading\n\n"
            "-# Services: \\[api\\](https://evil.example)\n"
            f"[View logs](<https://app.example.com/project/1/logs?serviceNames=%5B%22checkout%22%5D>) · [View alert](<{ALERT_URL}>)",
            "allowed_mentions": {"parse": []},
            "flags": 4,
        }

    @parameterized.expand(
        [
            ("long_error", (), None),
            (
                "long_error_context_and_data_link",
                ("Services: " + "api," * 400,) * 3,
                MessageLink(label="View logs", url="https://app.example.com/logs?" + "q" * 3000),
            ),
        ]
    )
    def test_a_long_message_stays_inside_what_discord_accepts(
        self, _name: str, context: tuple[str, ...], data_link: MessageLink | None
    ) -> None:
        message = alert_message(
            headline="API errors could not be checked",
            details=(MessageDetail(label="Error", value="x" * 5000), MessageDetail(label="Failed checks", value="3")),
            context=context,
            data_link=data_link,
        )

        content = content_for(message)

        assert len(content) <= MAX_CONTENT_CHARS
        assert "**Failed checks:** 3" in content
        assert content.endswith(f"[View alert](<{ALERT_URL}>)")


class TestDiscordTransport(SimpleTestCase):
    @parameterized.expand(
        [
            ("discord", "https://discord.com/api/webhooks/123/not-a-real-token", True),
            ("elsewhere", "https://example.com/api/webhooks/123/token", False),
            ("lookalike", "https://discord.com.evil.example/api/webhooks/123/token", False),
            ("userinfo", "https://discord.com@evil.example/api/webhooks/123/token", False),
        ]
    )
    def test_only_a_url_discord_issues_is_posted_to(self, _name: str, url: str, posted: bool) -> None:
        target = cast(AlertDestinationData, {"type": "discord", "webhook_url": url})

        with pinned_post(204) as adapter:
            if posted:
                DiscordTransport().deliver(team_id=2, target=target, message=alert_message())
            else:
                with pytest.raises(DeliveryError):
                    DiscordTransport().deliver(team_id=2, target=target, message=alert_message())

        assert bool(adapter.sent) is posted

    @parameterized.expand(
        [
            # Discord rejected the body PostHog built, which the owner cannot fix.
            ("invalid body", 400, None, False),
            ("bad token", 401, None, True),
            ("deleted webhook", 404, None, True),
            # Discord's host is not the owner's to change, so a missing name there is retried.
            ("host not found", 0, SSRFBlockedError(UNRESOLVED_HOST_REASON, host_not_found=True), False),
        ]
    )
    def test_only_a_client_error_the_owner_can_fix_is_a_refusal(
        self, _name: str, status: int, error: Exception | None, refused: bool
    ) -> None:
        target = cast(AlertDestinationData, {"type": "discord", "webhook_url": "https://discord.com/api/webhooks/1/x"})

        with pinned_post(status, error):
            with pytest.raises(DeliveryError) as raised:
                DiscordTransport().deliver(team_id=2, target=target, message=alert_message())

        assert isinstance(raised.value, DestinationRefused) is refused

    def test_a_send_waits_for_discord_to_save_the_message(self) -> None:
        url = "https://discord.com/api/webhooks/123/not-a-real-token?thread_id=456"
        target = cast(AlertDestinationData, {"type": "discord", "webhook_url": url})

        with pinned_post(200) as adapter:
            DiscordTransport().deliver(team_id=2, target=target, message=alert_message())

        assert adapter.sent[-1].url == f"{url}&wait=true"
