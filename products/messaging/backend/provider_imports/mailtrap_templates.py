"""Turns a Mailtrap email template into PostHog's Liquid, and says what did not carry over.

Mailtrap renders templates with plain Handlebars: values, `if`, `unless`, `each` and `with`, and no helpers of its own
(https://docs.mailtrap.io/general/email-templates/handlebars). The app passes every value as `template_variables` when
it sends, so each value becomes `variables.<name>`. A tag that doesn't convert stays as written, and a note names it.
Mailtrap fills `__unsubscribe_url__` and `__manage_subscriptions_url__` when it sends
(https://docs.mailtrap.io/email-live-sending/advanced/unsubscribe-settings-footers-and-links). Neither becomes PostHog's
preferences link, because no check of the template can be sure the link stays a link once the email renders, and the
preferences link must not reach another site. Both are removed, and a note asks for PostHog's link to be added.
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
_UNSUBSCRIBE_PLACEHOLDER = r"__(?:unsubscribe_url|manage_subscriptions_url)__"
# Anywhere, as Mailtrap fills it, except as a name inside `{{ }}`, where it is a value the app passes.
_UNSUBSCRIBE_LINK = re.compile(rf"(?<!\{{\{{)(?<!\{{\{{ )(?<!\.){_UNSUBSCRIBE_PLACEHOLDER}")
_PLAIN_NAME = re.compile(r"[A-Za-z_@][\w.@-]{0,40}")
# A tag of a Handlebars condition or loop, as in `{{#if a}}`, `{{^items}}` or `{{else if b}}`.
_BLOCK_TAG = re.compile(r"\{\{~?\s*(?:[#^/]|else\b)")
# A tag kept as written, whose arguments are text, not values the app passes.
_RAW = re.compile(r"\{% raw %\}.*?\{% endraw %\}", re.DOTALL)
_LIQUID_TAG = re.compile(r"\{[{%].{0,2000}?[%}]\}", re.DOTALL)
_APP_VALUE = re.compile(r"\bvariables\.([\w-]+)")


@frozen
class ConvertedText:
    text: str
    unsupported: tuple[str, ...] = ()
    app_values: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    # Mailtrap unsubscribe links that were removed.
    links_removed: bool = False
    malformed: bool = False
    too_large: bool = False


@frozen
class ConvertedTemplate:
    subject: str
    html: str
    text: str
    notes: tuple[str, ...] = ()
    has_content: bool = True
    # Why the template can't be sent, with every body left empty. A condition or loop that didn't convert, or a part
    # kept as written, would show every branch to every recipient.
    skip_reason: str | None = None


def convert_text(source: str | None, *, is_html: bool) -> ConvertedText:
    if not source:
        return ConvertedText(text="")
    # Removed before converting, and replaced with a space, so the braces on either side can't join into a tag, as
    # `{__unsubscribe_url__{{footer}}}` would join into raw HTML.
    source, removed = _UNSUBSCRIBE_LINK.subn(" ", source.replace("\x00", ""))
    if len(source) > _MAX_SOURCE_CHARS or source.count("{{") > _MAX_SOURCE_TAGS:
        return ConvertedText(text=_as_text(source, is_html), too_large=True, links_removed=removed > 0)
    converter = HandlebarsToLiquid(is_html=is_html, dialect="mailtrap")
    try:
        converted = converter.convert(_parse_nodes(_tokenize(source, is_html)))
    except _Malformed:
        return ConvertedText(text=_as_text(source, is_html), malformed=True, links_removed=removed > 0)
    except OutputTooLarge:
        return ConvertedText(text=_as_text(source, is_html), too_large=True, links_removed=removed > 0)
    return ConvertedText(
        text=converted,
        unsupported=tuple(dict.fromkeys(converter.unsupported)),
        app_values=tuple(dict.fromkeys(_APP_VALUE.findall("".join(_LIQUID_TAG.findall(_RAW.sub("", converted)))))),
        links=tuple(dict.fromkeys(_MAILTRAP_LINK.findall(converted))),
        links_removed=removed > 0,
    )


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
    unsupported = list(dict.fromkeys(tag for part in parts for tag in part.unsupported))
    if unsupported:
        them = "it" if len(unsupported) == 1 else "them"
        notes.append(
            f"PostHog can't convert {_listed(map(_tag_kind, unsupported))}, so the email shows {them} as written. "
            f"Rewrite {them} in "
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
    if any(part.links_removed for part in parts):
        notes.append(
            "PostHog removed Mailtrap's unsubscribe links from this template. Add PostHog's unsubscribe link, "
            "{{ unsubscribe_url }}, before you send it."
        )
    if unknown := sorted(f"__{link}__" for part in parts for link in part.links):
        them = "it" if len(unknown) == 1 else "them"
        notes.append(f"PostHog doesn't fill {_listed(unknown)}, so the email shows {them} as written. Remove {them}.")
    has_content = bool(html_source.strip() or text_source.strip())
    if skip_reason := _skip_reason(parts, unsupported):
        return ConvertedTemplate(
            subject="", html="", text="", notes=tuple(notes), has_content=has_content, skip_reason=skip_reason
        )
    return ConvertedTemplate(
        subject=subject.text, html=body_html.text, text=body_text.text, notes=tuple(notes), has_content=has_content
    )


def _skip_reason(parts: tuple[ConvertedText, ...], unsupported: list[str]) -> str | None:
    if any(part.malformed for part in parts):
        what = "this template, because it isn't valid Handlebars"
    elif any(part.too_large for part in parts):
        what = "this template, because it's too large to convert"
    elif blocks := list(dict.fromkeys(_tag_kind(tag) for tag in unsupported if _BLOCK_TAG.match(tag))):
        what = _listed(blocks)
    else:
        return None
    return (
        f"PostHog can't convert {what}, so this template wasn't imported: every recipient would get every branch. "
        "Rebuild it in PostHog."
    )


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _tag_kind(tag: str) -> str:
    """What kind of tag this is, such as "a `#each` block", without its arguments, which can hold private values."""
    body = tag.strip("{}~ \t\r\n")
    name = body.lstrip("#^/!~ ").split(maxsplit=1)[0] if body.lstrip("#^/!~ ") else ""
    plain = bool(_PLAIN_NAME.fullmatch(name))
    if body.startswith("#"):
        return f"a `#{name}` block" if plain else "a block"
    if body.startswith("^"):
        return "an inverse block"
    if body.startswith("/"):
        return "a closing tag"
    if body.startswith("!"):
        return "a comment"
    if name == "else":
        return "an `else` branch"
    if len(body.split()) > 1:
        return f"a `{name}` helper" if plain else "a helper"
    return "a variable"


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
