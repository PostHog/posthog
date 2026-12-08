from collections.abc import Callable, Iterable
from typing import Any

from posthog.dataclasses import frozen
from posthog.security.url_validation import is_discord_webhook_url, is_microsoft_teams_webhook_url

from products.cdp.backend.templates.discord import template_discord
from products.cdp.backend.templates.microsoft_teams import template_microsoft_teams


@frozen
class WebhookUrlRule:
    accepts: Callable[[str], bool]
    error: str


# Hog reads a placeholder in place of each secret input, so a template cannot check the shape of a
# secret value at runtime. These checks run on save instead, against the value the person typed.
_WEBHOOK_URL_RULES: dict[str, WebhookUrlRule] = {
    template_discord.template.id: WebhookUrlRule(
        accepts=is_discord_webhook_url, error=template_discord.WEBHOOK_URL_ERROR
    ),
    template_microsoft_teams.template.id: WebhookUrlRule(
        accepts=is_microsoft_teams_webhook_url, error=template_microsoft_teams.WEBHOOK_URL_ERROR
    ),
}


def _webhook_url_input(inputs: dict[str, Any]) -> dict[str, Any]:
    item = inputs.get("webhookUrl")
    return item if isinstance(item, dict) else {}


def webhook_url_error(
    template_id: str | None, inputs: dict[str, Any], *, stored_inputs: Iterable[dict[str, Any]] = ()
) -> str | None:
    """The error for a `webhookUrl` input that breaks its template's rule, or None.

    `inputs` are validated inputs. A value equal to a stored one passes, so a function or workflow
    saved before the rule existed can still be disabled or edited. Callers pass only live values
    that were accepted for the same template.
    """
    rule = _WEBHOOK_URL_RULES.get(template_id or "")
    item = _webhook_url_input(inputs)
    url = item.get("value")
    if rule is None or not isinstance(url, str) or not url:
        return None
    # A templated value, such as `{event.properties.webhook}`, is only known when each event renders
    # it, so a save cannot check it. Input validation compiles Hog templates to `bytecode` and marks
    # Liquid ones, so an input without either is a literal, braces included.
    is_template = "bytecode" in item or item.get("templating") == "liquid"
    if is_template and "{" in url:
        return None
    if any(url == _webhook_url_input(stored).get("value") for stored in stored_inputs):
        return None
    return None if rule.accepts(url) else rule.error
