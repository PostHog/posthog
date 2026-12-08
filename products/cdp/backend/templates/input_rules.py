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


def _webhook_url(inputs: dict[str, Any]) -> Any:
    item = inputs.get("webhookUrl")
    return item.get("value") if isinstance(item, dict) else None


def webhook_url_error(
    template_id: str | None, inputs: dict[str, Any], *, stored_inputs: Iterable[dict[str, Any]] = ()
) -> str | None:
    """The error for a `webhookUrl` input that breaks its template's rule, or None.

    A value equal to a stored one passes, so a function or workflow saved before the rule existed
    can still be disabled or edited.
    """
    rule = _WEBHOOK_URL_RULES.get(template_id or "")
    url = _webhook_url(inputs)
    # A value with a template, such as `{event.properties.webhook}`, is only known when each event
    # renders it, so a save cannot check it.
    if rule is None or not isinstance(url, str) or not url or "{" in url:
        return None
    if any(url == _webhook_url(stored) for stored in stored_inputs):
        return None
    return None if rule.accepts(url) else rule.error
