from products.cdp.backend.templates.helpers import SECRET_INPUT_PLACEHOLDER, BaseHogFunctionTemplateTest
from products.cdp.backend.templates.microsoft_teams.template_microsoft_teams import template as template_microsoft_teams


class TestTemplateMicrosoftTeams(BaseHogFunctionTemplateTest):
    template = template_microsoft_teams

    def _inputs(self, **kwargs):
        inputs = {
            "webhookUrl": "https://prod-180.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?api-version=2016-06-01",
            "text": "**max@posthog.com** triggered event: '$pageview'",
        }
        inputs.update(kwargs)
        return inputs

    def test_function_works(self):
        self.run_function(inputs=self._inputs())

        assert self.get_mock_fetch_calls()[0] == (
            "https://prod-180.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?api-version=2016-06-01",
            {
                "method": "POST",
                "headers": {
                    "Content-Type": "application/json",
                },
                "body": {
                    "type": "message",
                    "attachments": [
                        {
                            "contentType": "application/vnd.microsoft.card.adaptive",
                            "contentUrl": None,
                            "content": {
                                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                                "type": "AdaptiveCard",
                                "version": "1.2",
                                "body": [
                                    {
                                        "type": "TextBlock",
                                        "text": "**max@posthog.com** triggered event: '$pageview'",
                                        "wrap": True,
                                    }
                                ],
                            },
                        }
                    ],
                },
            },
        )

    def test_sends_to_a_secret_placeholder_url(self):
        self.run_function(inputs=self._inputs(webhookUrl=SECRET_INPUT_PLACEHOLDER))

        assert [call[0] for call in self.get_mock_fetch_calls()] == [SECRET_INPUT_PLACEHOLDER]
