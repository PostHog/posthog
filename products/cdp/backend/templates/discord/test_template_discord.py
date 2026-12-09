from parameterized import parameterized

from products.cdp.backend.templates.discord.template_discord import template as template_discord
from products.cdp.backend.templates.helpers import SECRET_INPUT_PLACEHOLDER, BaseHogFunctionTemplateTest


class TestTemplateDiscord(BaseHogFunctionTemplateTest):
    template = template_discord

    def _inputs(self, **kwargs):
        inputs = {
            "webhookUrl": "https://discord.com/api/webhooks/00000000000000000/xxxxxxxxxxxxxx",
            "content": "Alert <@123456789> triggered",
        }
        inputs.update(kwargs)
        return inputs

    def test_function_works(self):
        self.run_function(inputs=self._inputs())

        assert self.get_mock_fetch_calls()[0] == (
            "https://discord.com/api/webhooks/00000000000000000/xxxxxxxxxxxxxx",
            {
                "method": "POST",
                "headers": {
                    "Content-Type": "application/json",
                },
                "body": {
                    "content": "Alert <@123456789> triggered",
                    "allowed_mentions": {"parse": []},
                },
            },
        )

    @parameterized.expand(
        [
            ["none", []],
            ["roles_users", ["roles", "users"]],
            ["everyone", ["everyone", "roles", "users"]],
        ]
    )
    def test_allowed_mentions_maps_to_parse(self, choice, expected_parse):
        self.run_function(inputs=self._inputs(allowedMentions=choice))

        assert self.get_mock_fetch_calls()[0][1]["body"]["allowed_mentions"] == {"parse": expected_parse}

    def test_sends_to_a_secret_placeholder_url(self):
        self.run_function(inputs=self._inputs(webhookUrl=SECRET_INPUT_PLACEHOLDER))

        assert [call[0] for call in self.get_mock_fetch_calls()] == [SECRET_INPUT_PLACEHOLDER]
