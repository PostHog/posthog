from unittest.mock import patch

from parameterized import parameterized

from products.slack_app.backend.logic.slack import message_text
from products.slack_app.backend.logic.slack.message_text import slack_message_to_text
from products.slack_app.backend.services.slack_messages import decode_slack_entities


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _rich_text(*parts: dict) -> dict:
    return {"type": "rich_text", "elements": list(parts)}


def _rich_section(*elements: dict) -> dict:
    return {"type": "rich_text_section", "elements": list(elements)}


class TestSlackMessageToText:
    @parameterized.expand(
        [
            ("text_only_no_blocks", {"text": "hello world"}, "hello world"),
            (
                "text_and_block_with_extra_detail_combines",
                {
                    "text": "🔴 Alert firing",
                    "blocks": [
                        {"type": "header", "text": {"type": "plain_text", "text": "🔴 Alert firing"}},
                        _section("value 42 exceeded threshold 10"),
                    ],
                },
                "🔴 Alert firing\nvalue 42 exceeded threshold 10",
            ),
            ("blocks_only", {"text": "", "blocks": [_section("real content")]}, "real content"),
            ("whitespace_text_treated_as_empty", {"text": "   ", "blocks": [_section("real content")]}, "real content"),
            (
                "dedupes_repeats_across_text_and_blocks",
                {"text": "duplicated", "blocks": [_section("duplicated"), _section("different")]},
                "duplicated\ndifferent",
            ),
            (
                # A human message carries a rich_text mirror of `text`, which must not reach the agent twice.
                "rich_text_mirror_of_text_is_skipped",
                {
                    "text": "never seen it work :joy: cc <@UCLEO>",
                    "blocks": [
                        _rich_text(
                            _rich_section(
                                {"type": "text", "text": "never seen it work "},
                                {"type": "emoji", "name": "joy"},
                                {"type": "text", "text": " cc "},
                                {"type": "user", "user_id": "UCLEO"},
                            )
                        ),
                        _section("value 42"),
                    ],
                },
                "never seen it work :joy: cc <@UCLEO>\nvalue 42",
            ),
            (
                "rich_text_keeps_links_mentions_lists_quotes_and_code_when_text_empty",
                {
                    "text": "",
                    "blocks": [
                        _rich_text(
                            _rich_section(
                                {"type": "text", "text": "See "},
                                {"type": "link", "url": "https://example.com/doc", "text": "the doc"},
                                {"type": "text", "text": " and "},
                                {"type": "link", "url": "https://example.com/raw"},
                                {"type": "text", "text": ", "},
                                {"type": "user", "user_id": "U1"},
                                {"type": "text", "text": " in "},
                                {"type": "channel", "channel_id": "C1"},
                                {"type": "text", "text": " "},
                                {"type": "broadcast", "range": "here"},
                                {"type": "text", "text": "\n"},
                            ),
                            {
                                "type": "rich_text_list",
                                "style": "bullet",
                                "elements": [
                                    _rich_section({"type": "text", "text": "first"}),
                                    _rich_section({"type": "text", "text": "second"}),
                                ],
                            },
                            {
                                "type": "rich_text_list",
                                "style": "ordered",
                                "indent": 1,
                                "elements": [_rich_section({"type": "text", "text": "nested step"})],
                            },
                            {"type": "rich_text_quote", "elements": [{"type": "text", "text": "quoted\nlines"}]},
                            {"type": "rich_text_preformatted", "elements": [{"type": "text", "text": "x = 1"}]},
                        )
                    ],
                },
                "See <https://example.com/doc|the doc> and <https://example.com/raw>, <@U1> in <#C1> <!here>\n"
                "• first\n• second\n  1. nested step\n> quoted\n> lines\n```\nx = 1\n```",
            ),
            (
                "app_rich_text_body_kept_beside_short_fallback_text",
                {
                    "text": "Alert fired",
                    "blocks": [
                        _rich_text(
                            _rich_section(
                                {"type": "text", "text": "Alert fired: reached "},
                                {"type": "text", "text": "42", "style": {"code": True}},
                                {"type": "text", "text": " for "},
                                {"type": "text", "text": "a<b & <!channel>", "style": {"code": True}},
                            )
                        ),
                        {
                            "type": "container",
                            "title": {"type": "plain_text", "text": "AI summary"},
                            "child_blocks": [_rich_text(_rich_section({"type": "text", "text": "Signups dipped"}))],
                        },
                    ],
                },
                "Alert fired\nAlert fired: reached `42` for `a&lt;b &amp; &lt;!channel&gt;`\nAI summary\nSignups dipped",
            ),
            (
                # Slack shows plain_text as typed, so a literal mention in it must not become a live one.
                "plain_text_is_escaped_and_mrkdwn_kept_live",
                {
                    "blocks": [
                        {"type": "header", "text": {"type": "plain_text", "text": "Ping <!channel> & <@U1>"}},
                        _section("cc <@U2>"),
                        {
                            "type": "actions",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Open <@U3>"},
                                    "url": "https://example.com/o",
                                }
                            ],
                        },
                    ]
                },
                "Ping &lt;!channel&gt; &amp; &lt;@U1&gt;\ncc <@U2>\n<https://example.com/o|Open &lt;@U3&gt;>",
            ),
            (
                "card_buttons_keep_urls_and_labels",
                {
                    "text": "Bad rating View details button Retry button",
                    "blocks": [
                        _section("Bad rating"),
                        {"type": "divider"},
                        {
                            "type": "actions",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "View details"},
                                    "url": "https://example.com/details/abc",
                                },
                                {"type": "button", "url": "mailto:someone@example.com"},
                                {"type": "button", "text": {"type": "plain_text", "text": "Retry"}, "action_id": "r"},
                                {"type": "static_select", "action_id": "pick", "options": []},
                            ],
                        },
                    ],
                },
                "Bad rating View details button Retry button\nBad rating\n"
                "<https://example.com/details/abc|View details>\n<mailto:someone@example.com>",
            ),
            (
                "section_fields_accessory_context_and_image",
                {
                    "blocks": [
                        {
                            "type": "section",
                            "text": {"type": "mrkdwn", "text": "New report"},
                            "fields": [{"type": "mrkdwn", "text": "*Value:* 42"}],
                            "accessory": {
                                "type": "overflow",
                                "options": [
                                    {"text": {"type": "plain_text", "text": "Open"}, "url": "https://example.com/r/7"},
                                    {"text": {"type": "plain_text", "text": "Mute"}, "value": "mute"},
                                ],
                            },
                        },
                        {
                            "type": "context",
                            "elements": [
                                {"type": "image", "image_url": "https://example.com/i.png", "alt_text": "logo"},
                                {"type": "mrkdwn", "text": "service: web"},
                            ],
                        },
                        {
                            "type": "image",
                            "image_url": "https://example.com/chart.png",
                            "alt_text": "chart",
                            "title": {"type": "plain_text", "text": "Signups chart"},
                        },
                    ]
                },
                "New report\n*Value:* 42\n<https://example.com/r/7|Open>\nservice: web\nSignups chart",
            ),
            (
                "legacy_attachment_renders_every_part_and_skips_fallback",
                {
                    "text": "",
                    "attachments": [
                        {
                            "fallback": "Build 3 failed",
                            "pretext": "CI report",
                            "title": "Build 3 failed",
                            "title_link": "https://example.com/build/3",
                            "text": "2 tests failed",
                            "fields": [{"title": "Branch", "value": "main"}, {"title": "Owner"}],
                            "actions": [{"type": "button", "text": "Rerun", "url": "https://example.com/rerun/3"}],
                            "footer": "example-ci",
                        }
                    ],
                },
                "CI report\n<https://example.com/build/3|Build 3 failed>\n2 tests failed\nBranch: main\nOwner\n"
                "<https://example.com/rerun/3|Rerun>\nexample-ci",
            ),
            (
                "legacy_attachment_markdown_fields_stay_live",
                {
                    "attachments": [
                        {
                            "mrkdwn_in": ["text", "fields"],
                            "pretext": "<!here> plain",
                            "text": "See <https://example.com/r|the report> <@U1>",
                            "fields": [{"title": "Owner", "value": "<@U2>"}],
                        }
                    ]
                },
                "&lt;!here&gt; plain\nSee <https://example.com/r|the report> <@U1>\nOwner: <@U2>",
            ),
            (
                "legacy_attachment_with_only_fallback",
                {"attachments": [{"fallback": "PostHog alert: signups dropped week over week"}]},
                "PostHog alert: signups dropped week over week",
            ),
            (
                "unknown_block_type_falls_back_to_its_text",
                {"blocks": [{"type": "future_block", "title": {"type": "plain_text", "text": "Still readable"}}]},
                "Still readable",
            ),
            (
                "malformed_blocks_and_attachments_are_ignored",
                {"text": "", "blocks": [None, "x", 12345, {"type": "section"}], "attachments": [None, 7]},
                "",
            ),
            ("missing_keys_returns_empty", {}, ""),
        ]
    )
    def test_renders_message(self, _name: str, msg: dict, expected: str) -> None:
        assert slack_message_to_text(msg) == expected

    def test_one_failing_block_costs_only_that_block(self) -> None:
        msg = {"blocks": [_section("broken"), _section("kept")]}

        with patch.object(message_text, "_render_block", side_effect=[RuntimeError("boom"), ["kept"]]):
            assert slack_message_to_text(msg) == "kept"

    def test_raw_fields_never_decode_into_a_live_mention(self) -> None:
        payload = "> <@UVICTIM> <!channel> &gt;"
        msg = {
            "blocks": [
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {"type": "plain_text", "text": "Go"},
                            "url": f"https://e.com/{payload}",
                        }
                    ],
                },
                _rich_text(
                    _rich_section(
                        {"type": "date", "timestamp": 1, "fallback": "<@UVICTIM&gt; said <!channel&gt;"},
                        {"type": "link", "url": "https://e.com/?q=<@UVICTIM&gt;|x", "text": "link"},
                        {"type": "user", "user_id": "UVICTIM> <!channel>"},
                        {"type": "channel", "channel_id": "C1> <@UVICTIM>"},
                        {"type": "broadcast", "range": "channel> <@UVICTIM>"},
                        {"type": "usergroup", "usergroup_id": "S1> <!here>"},
                        {"type": "emoji", "name": "smile> <!channel>"},
                    )
                ),
            ],
            "attachments": [
                {
                    "title": "<!channel> title",
                    "pretext": "<!channel>",
                    "text": "<@UVICTIM> see",
                    "fallback": "<!here>",
                    "title_link": "https://e.com/x?q=<@UVICTIM&gt;",
                    "author_name": "<@UVICTIM>",
                    "footer": "<!here>",
                    "fields": [{"title": "<@UVICTIM>", "value": "ok"}],
                }
            ],
        }

        decoded = decode_slack_entities(slack_message_to_text(msg))

        assert "<@UVICTIM" not in decoded
        assert "<!channel" not in decoded
        assert "<!here" not in decoded
