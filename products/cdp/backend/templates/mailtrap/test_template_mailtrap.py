from typing import Optional

import pytest

from parameterized import parameterized

from products.cdp.backend.templates.helpers import BaseHogFunctionTemplateTest
from products.cdp.backend.templates.mailtrap.template_mailtrap import template_mailtrap_send_email


def create_inputs(overrides: Optional[dict] = None):
    inputs = {
        "api_token": "API_TOKEN",
        "host": "send.api.mailtrap.io",
        "template": {
            "to": "recipient@example.com",
            "from": "sender@example.com",
            "subject": "Test subject",
            "html": "<h1>Test</h1>",
            "text": "Test",
        },
    }
    if overrides:
        inputs.update(overrides)
    return inputs


class TestTemplateMailtrapSendEmail(BaseHogFunctionTemplateTest):
    template = template_mailtrap_send_email

    @parameterized.expand([("send.api.mailtrap.io",), ("bulk.api.mailtrap.io",)])
    def test_sends_email_through_the_chosen_stream(self, host: str):
        self.run_function(inputs=create_inputs({"host": host}))

        assert self.get_mock_fetch_calls() == [
            (
                f"https://{host}/api/send",
                {
                    "method": "POST",
                    "headers": {
                        "Authorization": "Bearer API_TOKEN",
                        "Content-Type": "application/json",
                    },
                    "body": {
                        "from": {"email": "sender@example.com"},
                        "to": [{"email": "recipient@example.com"}],
                        "subject": "Test subject",
                        "text": "Test",
                        "html": "<h1>Test</h1>",
                    },
                },
            )
        ]

    def test_skips_when_there_is_no_recipient(self):
        self.run_function(inputs=create_inputs({"template": {"to": ""}}))

        assert self.get_mock_fetch_calls() == []

    def test_raises_on_an_api_error(self):
        self.fetch_responses = {
            "https://send.api.mailtrap.io/api/send": {
                "status": 401,
                "body": {"success": False, "errors": ["Unauthorized"]},
            }
        }

        with pytest.raises(Exception, match="Error from Mailtrap API \\(status 401\\)"):
            self.run_function(inputs=create_inputs())

    @parameterized.expand(
        [
            ("html_only", {"text": ""}, {"html": "<h1>Test</h1>"}),
            ("text_only", {"html": None}, {"text": "Test"}),
        ]
    )
    def test_leaves_out_an_empty_body_part(self, _name: str, template_override: dict, expected_parts: dict):
        inputs = create_inputs()
        inputs["template"].update(template_override)

        self.run_function(inputs=inputs)

        body = self.get_mock_fetch_calls()[0][1]["body"]
        assert {key: body[key] for key in ("text", "html") if key in body} == expected_parts

    def test_parses_display_names_and_several_recipients(self):
        inputs = create_inputs()
        inputs["template"]["from"] = "Example Team <sender@example.com>"
        inputs["template"]["to"] = "Recipient One <one@example.com>, two@example.com"

        self.run_function(inputs=inputs)

        body = self.get_mock_fetch_calls()[0][1]["body"]
        assert body["from"] == {"email": "sender@example.com", "name": "Example Team"}
        assert body["to"] == [{"email": "one@example.com", "name": "Recipient One"}, {"email": "two@example.com"}]
