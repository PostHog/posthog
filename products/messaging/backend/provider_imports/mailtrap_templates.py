"""Turns a Mailtrap email template into PostHog's Liquid, and says what did not carry over.

Mailtrap renders templates with plain Handlebars: values, `if`, `unless`, `each` and `with`, and no helpers of its own
(https://docs.mailtrap.io/general/email-templates/handlebars). The app passes every value as `template_variables` when
it sends, so each value becomes `variables.<name>`. A tag that doesn't convert stays as written, and a note names it.
Mailtrap fills `__unsubscribe_url__` and `__manage_subscriptions_url__` when it sends
(https://docs.mailtrap.io/email-live-sending/advanced/unsubscribe-settings-footers-and-links). Both become PostHog's
`{{ unsubscribe_url }}`, which opens the person's preferences page, only where the whole link is that placeholder: an
`<a href>` in HTML, or a bare word in the plain text body. Anywhere else, such as an image URL, another site would
receive the preferences link, so the placeholder is removed and a note says so.
"""

import re
import html
from collections.abc import Iterable, Mapping
from html.parser import HTMLParser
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
_UNSUBSCRIBE_PLACEHOLDER = r"__(?P<name>unsubscribe_url|manage_subscriptions_url)__"
# Not inside `{{ }}`, where the name is a value the app passes, and not after a `.` or a word character.
_OUTSIDE_TAGS = r"(?<!\{\{)(?<!\{\{ )(?<![\w.])"
# A whole word of plain text, so the link is never part of another URL.
_TEXT_LINK = re.compile(rf"{_OUTSIDE_TAGS}(?<![^\s(<]){_UNSUBSCRIBE_PLACEHOLDER}(?![^\s)>.,;:!?])")
_ANY_UNSUBSCRIBE_LINK = re.compile(rf"{_OUTSIDE_TAGS}{_UNSUBSCRIBE_PLACEHOLDER}(?!\w)")
# One attribute of a start tag, read the way browsers read it.
_ATTRIBUTE = re.compile(r"""[\s/]*(?P<attr>[^\s/>][^\s/=>]*)(?:\s*=\s*(?P<value>'[^']*'|"[^"]*"|(?!['"])[^\s>]*))?""")
# Stands in for PostHog's link while the template converts. The source holds no NUL, so a template can't forge it.
_LINK_MARK = "\x00posthog-link:{name}\x00"
_MARKED_LINK = re.compile("\x00posthog-link:(?P<name>unsubscribe_url|manage_subscriptions_url)\x00")
# How far around a plain-text link the trimmed-tag check looks.
_WORD_LOOKAROUND = 200
_TRIMMED_BEFORE = re.compile(r"-[}%]\}\s*\Z")
_TRIMMED_AFTER = re.compile(r"\s*\{[{%]-")
_PLAIN_NAME = re.compile(r"[A-Za-z_@][\w.@-]{0,40}")
# A tag of a Handlebars condition or loop, as in `{{#if a}}`, `{{^items}}` or `{{else if b}}`.
_BLOCK_TAG = re.compile(r"\{\{~?\s*(?:[#^/]|else\b)")
# A Liquid tag that can drop or repeat what follows it when the email renders, which `raw` can't.
_CONTROL_TAG = re.compile(r"\{%-?\s*(?!(?:end)?raw\b)\w")
_PREFERENCES_LINK = "{{ unsubscribe_url }}"
_LIQUID_TAG = re.compile(r"\{[{%].{0,2000}?[%}]\}", re.DOTALL)
_APP_VALUE = re.compile(r"\bvariables\.([\w-]+)")


@frozen
class ConvertedText:
    text: str
    unsupported: tuple[str, ...] = ()
    app_values: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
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
    # Conditions and loops that didn't convert. Their tags print as text, so every branch would reach every recipient.
    unconverted_blocks: tuple[str, ...] = ()
    # A part that is printed as written, because it isn't valid Handlebars or is too large to convert.
    as_written: bool = False


def convert_text(source: str | None, *, is_html: bool, links_allowed: bool = True) -> ConvertedText:
    if not source:
        return ConvertedText(text="")
    source = source.replace("\x00", "")
    if len(source) > _MAX_SOURCE_CHARS or source.count("{{") > _MAX_SOURCE_TAGS:
        return ConvertedText(text=_as_text(source, is_html), too_large=True)
    source, removed_early = _place_links(source, is_html=is_html, links_allowed=links_allowed)
    converter = HandlebarsToLiquid(is_html=is_html, dialect="mailtrap")
    try:
        converted = converter.convert(_parse_nodes(_tokenize(source, is_html)))
    except _Malformed:
        return ConvertedText(text=_as_text(_MARKED_LINK.sub("", source), is_html), malformed=True)
    except OutputTooLarge:
        return ConvertedText(text=_as_text(_MARKED_LINK.sub("", source), is_html), too_large=True)
    finished = _finish_links(converted, is_html=is_html)
    return ConvertedText(
        text=finished.text,
        unsupported=tuple(dict.fromkeys(converter.unsupported)),
        app_values=tuple(dict.fromkeys(_APP_VALUE.findall("".join(_LIQUID_TAG.findall(converted))))),
        links=tuple(dict.fromkeys((*finished.swapped, *_unknown_links(converted)))),
        links_removed=removed_early or finished.removed,
    )


def _unknown_links(converted: str) -> list[str]:
    return [link for link in _MAILTRAP_LINK.findall(converted) if link not in _UNSUBSCRIBE_LINKS]


def _place_links(source: str, *, is_html: bool, links_allowed: bool) -> tuple[str, bool]:
    """The source with each unsubscribe placeholder that looks like a whole link marked, and every other one removed.

    This runs on the source, before conversion, so a removed placeholder can't join the text around it into Liquid,
    as `{__unsubscribe_url__{ person.id }}` would. Anywhere but a whole link, PostHog's link would reach another site,
    such as an image's host."""
    if links_allowed and is_html:
        parts: list[str] = []
        done = 0
        for span in _HrefLinks.find(source, _UNSUBSCRIBE_PLACEHOLDER):
            parts += [source[done : span.start], _LINK_MARK.format(name=span.name)]
            done = span.end
        source = "".join([*parts, source[done:]])
    elif links_allowed:
        source = _TEXT_LINK.sub(lambda match: _LINK_MARK.format(name=match["name"]), source)
    source, removed = _ANY_UNSUBSCRIBE_LINK.subn("", source)
    return source, removed > 0


@frozen
class _FinishedLinks:
    text: str
    # The names of the placeholders that became PostHog's link.
    swapped: tuple[str, ...]
    removed: bool


@frozen
class _LinkSpan:
    start: int
    end: int
    name: str


def _finish_links(converted: str, *, is_html: bool) -> _FinishedLinks:
    """The converted text with each marked link that is still whole, an `<a href>` in HTML or a word of its own in
    plain text, turned into PostHog's link and every other one removed, the names turned, and whether any was removed.

    The source pass can be fooled by what conversion drops, such as a Handlebars comment that seems to close an
    attribute or trims the space before a word, so this checks the output again. A condition or loop before the link
    can drop text that separates it when the email renders, so a link after one is removed too."""
    control = _CONTROL_TAG.search(converted)
    limit = control.start() if control else len(converted)
    if is_html:
        kept = {span.start for span in _HrefLinks.find(converted, _MARKED_LINK.pattern) if span.end <= limit}
    else:
        kept = {link.start() for link in _MARKED_LINK.finditer(converted) if link.end() <= limit and _is_word(link)}
    swapped: list[str] = []
    removed = False

    def finish(match: re.Match[str]) -> str:
        nonlocal removed
        if match.start() not in kept:
            removed = True
            # A space, not nothing, so the text on either side can't join into Liquid, as `{` and `{ person.id }}` would.
            return " "
        swapped.append(match["name"])
        return _PREFERENCES_LINK

    text = _MARKED_LINK.sub(finish, converted)
    return _FinishedLinks(text=text, swapped=tuple(swapped), removed=removed)


def _is_word(link: re.Match[str]) -> bool:
    """Whether the marked link stands apart from the text around it in plain text, so no other URL can take it in."""
    text = link.string
    before = text[max(0, link.start() - _WORD_LOOKAROUND) : link.start()]
    after = text[link.end() : link.end() + _WORD_LOOKAROUND]
    # A trimmed Liquid tag next to the link removes the space beside it when the email renders. A window of nothing
    # but spaces can't show whether one is there.
    if (
        _TRIMMED_BEFORE.search(before)
        or _TRIMMED_AFTER.match(after)
        or (before.isspace() and link.start() > len(before))
    ):
        return False
    return (not before or before[-1] in " \t\r\n(<") and (not after or after[0] in " \t\r\n)>.,;:!?")


class _HrefLinks(HTMLParser):
    """Finds each `<a>` tag whose href is exactly a match of a pattern. A parser, not a pattern, tells a real tag from
    `<a href=` written inside another tag's attribute or a comment."""

    def __init__(self, source: str, value: str) -> None:
        super().__init__(convert_charrefs=False)
        self._line_starts = [0, *(match.end() for match in re.finditer("\n", source))]
        self._value = re.compile(value)
        self.spans: list[_LinkSpan] = []

    @classmethod
    def find(cls, source: str, value: str) -> list[_LinkSpan]:
        """Where each match sits in ``source``, and its ``name`` group."""
        parser = cls(source, value)
        parser.feed(source)
        parser.close()
        return parser.spans

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        text = self.get_starttag_text()
        if tag != "a" or not text:
            return
        line, column = self.getpos()
        offset = self._line_starts[line - 1] + column
        position = 2
        while (attribute := _ATTRIBUTE.match(text, position)) and attribute.end() > position:
            position = attribute.end()
            if attribute["attr"].lower() != "href":
                continue
            value = attribute["value"] or ""
            quoted = value[:1] in ("'", '"')
            link = self._value.fullmatch(value[1:-1] if quoted else value)
            if link:
                start = offset + attribute.start("value") + quoted
                self.spans.append(_LinkSpan(start=start, end=start + len(link[0]), name=link["name"]))
            # A browser reads only the first href of a tag.
            return


def convert_template(template: Mapping[str, Any]) -> ConvertedTemplate:
    """The template's subject and bodies in Liquid, with notes on anything to review."""
    subject_source = _text(template.get("subject"))
    html_source = _text(template.get("body_html"))
    text_source = _text(template.get("body_text"))
    subject = convert_text(subject_source, is_html=False, links_allowed=False)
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
    notes.extend(_link_notes({link for part in parts for link in part.links}))
    if any(part.links_removed for part in parts):
        notes.append(
            "PostHog removed Mailtrap's unsubscribe link where it couldn't be sure the link stays a link's address, such "
            "as in an image, the subject or after a condition, so no other site gets the person's preferences link. Add "
            "{{ unsubscribe_url }} to a link where you need one."
        )
    return ConvertedTemplate(
        subject=subject.text,
        html=body_html.text,
        text=body_text.text,
        notes=tuple(notes),
        has_content=bool(html_source.strip() or text_source.strip()),
        unconverted_blocks=tuple(dict.fromkeys(_tag_kind(tag) for tag in unsupported if _BLOCK_TAG.match(tag))),
        as_written=any(part.malformed or part.too_large for part in parts),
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
