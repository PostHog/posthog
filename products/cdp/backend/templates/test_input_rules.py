from django.test import SimpleTestCase

from parameterized import parameterized

from products.cdp.backend.templates.discord.template_discord import WEBHOOK_URL_ERROR as DISCORD_URL_ERROR
from products.cdp.backend.templates.input_rules import webhook_url_error
from products.cdp.backend.templates.microsoft_teams.template_microsoft_teams import WEBHOOK_URL_ERROR as TEAMS_URL_ERROR

OTHER_URL = "https://webhook.site/def"


def _inputs(url: str) -> dict:
    return {"webhookUrl": {"value": url}}


class TestWebhookUrlError(SimpleTestCase):
    @parameterized.expand(
        [
            ("discord", "template-discord", "https://discord.com/api/webhooks/abc", None),
            ("discord_other_host", "template-discord", OTHER_URL, DISCORD_URL_ERROR),
            (
                "teams_logic_apps_without_port",
                "template-microsoft-teams",
                "https://prod-1.westus.logic.azure.com/workflows/a/triggers/manual/paths/invoke?api-version=1",
                None,
            ),
            ("teams_other_host", "template-microsoft-teams", OTHER_URL, TEAMS_URL_ERROR),
            ("template_without_rule", "template-webhook", OTHER_URL, None),
            ("templated", "template-discord", "{event.properties.webhook}", None),
            (
                "literal_brace_with_templating_off",
                "template-discord",
                "https://webhook.site/{x}",
                DISCORD_URL_ERROR,
                False,
            ),
        ]
    )
    def test_checks_a_new_webhook_url(
        self, _name: str, template_id: str, url: str, error: str | None, templating: bool | None = None
    ) -> None:
        inputs = _inputs(url)
        if templating is not None:
            inputs["webhookUrl"]["templating"] = templating

        assert webhook_url_error(template_id, inputs) == error

    @parameterized.expand([("first_stored_variant", 0), ("second_stored_variant", 1)])
    def test_skips_a_url_stored_before_the_rule(self, _name: str, index: int) -> None:
        stored_inputs: list[dict] = [{}, {}]
        stored_inputs[index] = _inputs(OTHER_URL)

        assert webhook_url_error("template-discord", _inputs(OTHER_URL), stored_inputs=stored_inputs) is None
