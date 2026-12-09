from collections.abc import Callable, Iterable
from typing import Any, cast

from posthog.hogql import ast
from posthog.hogql.parser import parse_string_template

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


def _fixed_url(item: dict[str, Any]) -> str | None:
    """The URL every send uses, or None when each event renders its own.

    Input validation compiles a Hog template to `bytecode` and marks a Liquid one, so an item with
    neither is a literal, braces included. A Hog template without a placeholder, such as one with
    an escaped brace, parses to a constant, so it is checked as the text it renders.
    """
    url = item.get("value")
    if not isinstance(url, str) or not url:
        return None
    if item.get("templating") == "liquid":
        return None if "{{" in url or "{%" in url else url
    if "bytecode" in item:
        # Typed as a Call, but a template without placeholders parses to a Constant.
        node = cast(ast.Expr, parse_string_template(url))
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
    return url


def webhook_url_error(
    template_id: str | None, inputs: dict[str, Any], *, stored_inputs: Iterable[dict[str, Any]] = ()
) -> str | None:
    """The error for a `webhookUrl` input that breaks its template's rule, or None.

    `inputs` are validated inputs. A value equal to a stored one passes, so a function or workflow
    saved before the rule existed can still be disabled or edited. Callers pass only live values
    that were accepted for the same template.
    """
    rule = _WEBHOOK_URL_RULES.get(template_id or "")
    if rule is None:
        return None
    item = _webhook_url_input(inputs)
    url = _fixed_url(item)
    if url is None:
        return None
    if any(item.get("value") == _webhook_url_input(stored).get("value") for stored in stored_inputs):
        return None
    return None if rule.accepts(url) else rule.error
