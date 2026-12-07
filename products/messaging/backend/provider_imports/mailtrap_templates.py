"""Turns a Mailtrap email template into PostHog's Liquid, and says what did not carry over.

Mailtrap renders templates with plain Handlebars: values, `if`, `unless`, `each` and `with`, and no helpers of its own
(https://docs.mailtrap.io/general/email-templates/handlebars). The app passes every value as `template_variables` when
it sends, so each value becomes `variables.<name>`. A tag that doesn't convert stays as written, and a note names it.
Mailtrap fills `__unsubscribe_url__` and `__manage_subscriptions_url__` when it sends
(https://docs.mailtrap.io/email-live-sending/advanced/unsubscribe-settings-footers-and-links), and both become PostHog's
`{{ unsubscribe_url }}`, which opens the preferences page.
"""

import re
import html
from collections.abc import Iterable, Mapping
from typing import Any

from posthog.dataclasses import frozen

from products.messaging.backend.provider_imports.handlebars_liquid import HandlebarsToLiquid, OutputTooLarge
from products.messaging.backend.provider_imports.liquid_text import literal_liquid
from products.messaging.backend.provider_imports.sendgrid_handlebars import _Malformed, _parse_nodes, _tokenize

_MAX_NOTED = 5
# Liquid can't parse a longer template.
_MAX_OUTPUT_CHARS = 5_000_000
# Checked before tokenizing, because the tokens and syntax tree of a template take many times its size in memory.
_MAX_SOURCE_CHARS = 1_000_000
_MAX_SOURCE_TAGS = 20_000
# Not after a `.` or a word character, so a value the app passes under the same name stays the app's.
_MAILTRAP_LINK = re.compile(r"(?<![\w.])__([a-z_]+_url)__(?!\w)")
_UNSUBSCRIBE_LINKS = frozenset({"unsubscribe_url", "manage_subscriptions_url"})
_LIQUID_TAG = re.compile(r"\{[{%].{0,2000}?[%}]\}", re.DOTALL)
_APP_VALUE = re.compile(r"\bvariables\.([\w-]+)")


@frozen
class ConvertedText:
    text: str
    unsupported: tuple[str, ...] = ()
    app_values: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    malformed: bool = False
    too_large: bool = False


@frozen
class ConvertedTemplate:
    subject: str
    html: str
    text: str
    notes: tuple[str, ...] = ()
    has_content: bool = True


def convert_text(source: str | None, *, is_html: bool) -> ConvertedText:
    if not source:
        return ConvertedText(text="")
    source = source.replace("\x00", "")
    if len(source) > _MAX_SOURCE_CHARS or source.count("{{") > _MAX_SOURCE_TAGS:
        return ConvertedText(text=_as_text(source, is_html), too_large=True)
    converter = HandlebarsToLiquid(is_html=is_html, dialect="mailtrap")
    try:
        converted = converter.convert(_parse_nodes(_tokenize(source, is_html)))
    except _Malformed:
        return ConvertedText(text=_as_text(source, is_html), malformed=True)
    except OutputTooLarge:
        return ConvertedText(text=_as_text(source, is_html), too_large=True)
    return ConvertedText(
        text=_MAILTRAP_LINK.sub(_unsubscribe_link, converted),
        unsupported=tuple(dict.fromkeys(converter.unsupported)),
        app_values=tuple(dict.fromkeys(_APP_VALUE.findall("".join(_LIQUID_TAG.findall(converted))))),
        links=tuple(dict.fromkeys(_MAILTRAP_LINK.findall(converted))),
    )


def _unsubscribe_link(match: re.Match[str]) -> str:
    return "{{ unsubscribe_url }}" if match.group(1) in _UNSUBSCRIBE_LINKS else match.group(0)


def convert_template(template: Mapping[str, Any]) -> ConvertedTemplate:
    """The template's subject and bodies in Liquid, with notes on anything to review."""
    subject_source = _text(template.get("subject"))
    html_source = _text(template.get("body_html"))
    text_source = _text(template.get("body_text"))
    subject = convert_text(subject_source, is_html=False)
    body_html = convert_text(html_source, is_html=True)
    body_text = convert_text(text_source, is_html=False)
    parts = (subject, body_html, body_text)
    notes: list[str] = []
    if unsupported := list(dict.fromkeys(tag for part in parts for tag in part.unsupported)):
        them = "it" if len(unsupported) == 1 else "them"
        notes.append(
            f"PostHog can't convert {_listed(unsupported)}, so the email shows {them} as written. Rewrite {them} in "
            "Liquid."
        )
    if any(part.malformed for part in parts):
        notes.append("This template isn't valid Handlebars, so it appears as plain text. Rewrite it in Liquid.")
    if any(part.too_large for part in parts):
        notes.append("This template is too large to convert, so it appears as plain text. Rewrite it in Liquid.")
    if not subject_source.strip():
        notes.append("This template has no subject in Mailtrap. Add one before you send it.")
    if not html_source.strip() and text_source.strip():
        notes.append("This template has only a plain text body in Mailtrap. Add an HTML version in PostHog.")
    if app_values := list(dict.fromkeys(name for part in parts for name in part.app_values)):
        notes.append(
            f"Your app passes {_listed(app_values)} as template variables when it sends this template. Pass them as "
            "variables when it sends through PostHog. A broadcast or workflow doesn't pass them, so they print empty "
            "there."
        )
    notes.extend(_link_notes({link for part in parts for link in part.links}))
    return ConvertedTemplate(
        subject=subject.text,
        html=body_html.text,
        text=body_text.text,
        notes=tuple(notes),
        has_content=bool(html_source.strip() or text_source.strip()),
    )


def _link_notes(links: set[str]) -> list[str]:
    notes: list[str] = []
    if "unsubscribe_url" in links:
        notes.append(
            "Mailtrap's unsubscribe link now opens PostHog's preferences page, where people can leave all marketing "
            "email."
        )
    if "manage_subscriptions_url" in links:
        notes.append(
            "Mailtrap's manage subscriptions link now opens PostHog's preferences page. Mailtrap's subscription topics "
            "don't carry over, so add a message category for each and put this template in one."
        )
    if unknown := sorted(f"__{link}__" for link in links - _UNSUBSCRIBE_LINKS):
        them = "it" if len(unknown) == 1 else "them"
        notes.append(f"PostHog doesn't fill {_listed(unknown)}, so the email shows {them} as written. Remove {them}.")
    return notes


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _listed(names: Iterable[str]) -> str:
    unique = list(dict.fromkeys(names))
    more = f" and {len(unique) - _MAX_NOTED} more" if len(unique) > _MAX_NOTED else ""
    return ", ".join(unique[:_MAX_NOTED]) + more


def _as_text(source: str, is_html: bool) -> str:
    """The source as text, so none of its markup or tags render."""
    # Escaping makes a character at most five long, so this much of the source always fits what Liquid parses.
    kept = source[: _MAX_OUTPUT_CHARS // 5]
    escaped = html.escape(kept, quote=False) if is_html else kept
    return literal_liquid(escaped)
