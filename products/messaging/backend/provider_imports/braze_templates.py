"""Turns Braze's Liquid into PostHog's Liquid, and says what did not carry over.

Braze writes standard Liquid, but names a user's values with `${...}`: `{{${first_name}}}` for a default attribute,
`{{custom_attribute.${plan}}}` for a custom one, `{{api_trigger_properties.${code}}}` for a value an API send passes,
and `{{content_blocks.${footer}}}` to include a Content Block. See
https://www.braze.com/docs/user_guide/personalization_and_dynamic_content/liquid/supported_personalization_tags/.

Each Liquid span converts on its own. A span PostHog can't convert shows as text, so the email never runs Braze-only
code, and a note names it.
"""

import re
from collections.abc import Callable, Iterable

from posthog.dataclasses import frozen

from products.messaging.backend.provider_imports.liquid_text import literal_liquid

_MAX_NOTED = 5
# Liquid can't parse a longer template.
_MAX_OUTPUT_CHARS = 5_000_000
MAX_BLOCK_DEPTH = 3
# A `${...}` ends in a brace, so it's read whole, or `{{${name}}}` would end one brace early. A `$` that starts one
# matches only as part of it, so a long run of them can't be split in many ways.
_SPAN_PART = r"(?:\$\{[^{}]{0,200}\}|[^$]|\$(?!\{))"
_SPAN = re.compile(rf"\{{\{{{_SPAN_PART}{{0,2000}}?\}}\}}|\{{%{_SPAN_PART}{{0,2000}}?%\}}", re.DOTALL)
_TAG_NAME = re.compile(r"\{%-?\s*(\w+)")
# Braze reads `{{...}}` inside a tag the same as the bare value, as in `{% if {{${first_name}}} == 'Ada' %}`.
_NESTED_OUTPUT = re.compile(r"\{\{-?((?:\$\{[^{}]{0,200}\}|[^{}]){0,2000}?)-?\}\}")
# A tag that runs, not one `literal_liquid` turned into text as `{{ "{%" }}`.
_LIVE_TAG = re.compile(r"\{%(?!\")-?\s*(\w+)")
_BLOCK_ENDS = {
    "if": "endif",
    "unless": "endunless",
    "for": "endfor",
    "case": "endcase",
    "capture": "endcapture",
    "tablerow": "endtablerow",
    "comment": "endcomment",
    "raw": "endraw",
}
_INNER_TAGS = {"else": ("if", "unless", "for", "case"), "elsif": ("if", "unless"), "when": ("case",)}
_BLOCK_INCLUDE = re.compile(r"\{\{-?\s*content_blocks\.\$\{([^}]{1,200})\}\s*-?\}\}")
_PREFIXED = re.compile(r"(\b[a-z_]+)\.\$\{([^}]{1,200})\}")
_ATTRIBUTE = re.compile(r"\$\{([^}]{1,200})\}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The tags of standard Liquid that PostHog's Liquid runs. Every other tag is Braze's own, such as Connected Content or
# a catalog lookup, or reads a file PostHog doesn't have, such as `include`.
_LIQUID_TAGS = frozenset(
    {
        "assign",
        "break",
        "capture",
        "case",
        "comment",
        "continue",
        "cycle",
        "decrement",
        "echo",
        "else",
        "elsif",
        "endcapture",
        "endcase",
        "endcomment",
        "endfor",
        "endif",
        "endraw",
        "endtablerow",
        "endunless",
        "for",
        "if",
        "increment",
        "liquid",
        "raw",
        "tablerow",
        "unless",
        "when",
    }
)
_DEFAULT_ATTRIBUTES = {
    "first_name": "person.properties.first_name",
    "last_name": "person.properties.last_name",
    "email_address": "person.properties.email",
    "user_id": "person.properties.braze_external_id",
    "braze_id": "person.properties.braze_id",
    "city": "person.properties.home_city",
    "country": "person.properties.country",
    "language": "person.properties.language",
    "time_zone": "person.properties.time_zone",
    "set_user_to_unsubscribed_url": "unsubscribe_url",
    "unsubscribe_url": "unsubscribe_url",
}
_PREFIXES: dict[str, Callable[[str], str]] = {
    "custom_attribute": lambda name: _path("person.properties", name),
    "api_trigger_properties": lambda name: _path("variables", name),
    "event_properties": lambda name: _path("event.properties", name),
}


@frozen
class ConvertedText:
    text: str
    # Braze tags and values PostHog can't convert, as written.
    unsupported: tuple[str, ...] = ()
    # Content Blocks the text includes that PostHog couldn't find.
    missing_blocks: tuple[str, ...] = ()
    app_values: tuple[str, ...] = ()
    too_large: bool = False
    # A tag shown as text left its block without a start or an end, so every tag shows as text.
    blocks_shown: bool = False


@frozen
class ConvertedTemplate:
    subject: str
    html: str
    text: str
    preheader: str
    notes: tuple[str, ...] = ()
    has_content: bool = True


class _TooLarge(Exception):
    pass


class _Conversion:
    """What one conversion found, and how many characters its included Content Blocks have added so far."""

    def __init__(self) -> None:
        self.unsupported: list[str] = []
        self.missing: list[str] = []
        self.app_values: list[str] = []
        self.included_chars = 0


class LiquidConverter:
    """Converts Braze Liquid, putting each included Content Block's own converted content where the block was."""

    def __init__(self, blocks: Callable[[str], str | None]) -> None:
        # The content of a Content Block by its name, or None when Braze has no such block.
        self._blocks = blocks

    def convert(self, source: str | None) -> ConvertedText:
        if not source:
            return ConvertedText(text="")
        conversion = _Conversion()
        try:
            text: str | None = self._convert(source.replace("\x00", ""), conversion, ())
        except _TooLarge:
            text = None
        if text is None or len(text) > _MAX_OUTPUT_CHARS:
            return ConvertedText(text=literal_liquid(source[: _MAX_OUTPUT_CHARS // 2]), too_large=True)
        blocks_shown = not _blocks_balanced(text)
        return ConvertedText(
            text=_LIVE_TAG_OPENING.sub('{{ "{%" }}', text) if blocks_shown else text,
            blocks_shown=blocks_shown,
            unsupported=tuple(dict.fromkeys(conversion.unsupported)),
            missing_blocks=tuple(dict.fromkeys(conversion.missing)),
            app_values=tuple(dict.fromkeys(conversion.app_values)),
        )

    def _convert(self, source: str, conversion: _Conversion, including: tuple[str, ...]) -> str:
        def replace(match: re.Match[str]) -> str:
            span = match.group(0)
            if span.startswith("{%"):
                span = _NESTED_OUTPUT.sub(lambda nested: nested.group(1).strip(), span)
            # A second opening inside the span means the first never closed.
            if "{{" in span[2:] or "{%" in span[2:]:
                conversion.unsupported.append("a {{ or {% that never closes")
                return literal_liquid(span)
            if include := _BLOCK_INCLUDE.fullmatch(span):
                return self._include(include.group(1).strip(), span, conversion, including)
            if (tag := _TAG_NAME.match(span)) and tag.group(1) not in _LIQUID_TAGS:
                conversion.unsupported.append(f"{{% {tag.group(1)} %}}")
                return literal_liquid(span)
            converted = _convert_references(span, conversion.app_values)
            if converted is None:
                conversion.unsupported.append(_shown_span(span))
                return literal_liquid(span)
            return converted

        parts: list[str] = []
        end = 0
        for match in _SPAN.finditer(source):
            parts.extend((self._plain(source[end : match.start()], conversion), replace(match)))
            end = match.end()
        parts.append(self._plain(source[end:], conversion))
        return "".join(parts)

    def _plain(self, text: str, conversion: _Conversion) -> str:
        """Text between spans. A `{{` or `{%` here never closed, so PostHog's Liquid couldn't parse it."""
        if "{{" not in text and "{%" not in text:
            return text
        conversion.unsupported.append("a {{ or {% that never closes")
        return literal_liquid(text)

    def _include(self, name: str, span: str, conversion: _Conversion, including: tuple[str, ...]) -> str:
        content = self._blocks(name) if name not in including and len(including) < MAX_BLOCK_DEPTH else None
        if content is None:
            if name in including or len(including) >= MAX_BLOCK_DEPTH:
                conversion.unsupported.append(span)
            else:
                conversion.missing.append(name)
            return literal_liquid(span)
        converted = self._convert(content, conversion, (*including, name))
        # A block included many times, or inside other blocks, would otherwise grow the email without bound before the
        # length check at the end.
        conversion.included_chars += len(converted)
        if conversion.included_chars > _MAX_OUTPUT_CHARS:
            raise _TooLarge
        return converted


_LIVE_TAG_OPENING = re.compile(r"\{%(?!\")")


def _blocks_balanced(text: str) -> bool:
    """Whether every block that runs has its start, end and inner tags, so PostHog's Liquid can parse it."""
    open_blocks: list[str] = []
    for tag in _LIVE_TAG.finditer(text):
        name = tag.group(1)
        if open_blocks and open_blocks[-1] in ("raw", "comment") and name != _BLOCK_ENDS[open_blocks[-1]]:
            continue
        if name in _BLOCK_ENDS:
            open_blocks.append(name)
        elif name.startswith("end") and name[3:] in _BLOCK_ENDS:
            if not open_blocks or open_blocks.pop() != name[3:]:
                return False
        elif name in _INNER_TAGS and (not open_blocks or open_blocks[-1] not in _INNER_TAGS[name]):
            return False
    return not open_blocks


def _convert_references(span: str, app_values: list[str]) -> str | None:
    """The span with each Braze value named the PostHog way, or None when one of them has no PostHog name."""
    failed = False

    def prefixed(match: re.Match[str]) -> str:
        nonlocal failed
        prefix, name = match.group(1), match.group(2).strip()
        convert = _PREFIXES.get(prefix)
        if convert is None or not name:
            failed = True
            return match.group(0)
        if prefix == "api_trigger_properties":
            app_values.append(name)
        return convert(name)

    def attribute(match: re.Match[str]) -> str:
        nonlocal failed
        path = _DEFAULT_ATTRIBUTES.get(match.group(1).strip())
        if path is None:
            failed = True
            return match.group(0)
        return path

    converted = _ATTRIBUTE.sub(attribute, _PREFIXED.sub(prefixed, span))
    return None if failed else converted


def _path(base: str, name: str) -> str:
    if _IDENTIFIER.fullmatch(name):
        return f"{base}.{name}"
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'{base}["{escaped}"]'


def _shown_span(span: str) -> str:
    return span if len(span) <= 80 else f"{span[:77]}..."


def convert_template(
    subject: str | None,
    body: str | None,
    plaintext: str | None,
    preheader: str | None,
    converter: LiquidConverter,
) -> ConvertedTemplate:
    """A Braze email template's parts in PostHog's Liquid, with notes on anything to review."""
    parts = [converter.convert(_text(value)) for value in (subject, body, plaintext, preheader)]
    notes: list[str] = []
    if unsupported := [tag for part in parts for tag in part.unsupported]:
        them = "it" if len(dict.fromkeys(unsupported)) == 1 else "them"
        notes.append(
            f"PostHog can't convert {_listed(unsupported)}, so the email shows {them} as written. Rewrite {them} in "
            f"Liquid or remove {them}."
        )
    if missing := [name for part in parts for name in part.missing_blocks]:
        notes.append(
            f"This template includes Content Blocks Braze didn't share: {_listed(missing)}. The email shows the include "
            "as written. Paste the block's content in its place."
        )
    if any(part.blocks_shown for part in parts):
        notes.append(
            "PostHog couldn't convert a condition or loop in this template, so the email shows its {% %} tags as "
            "written. Rewrite them in Liquid."
        )
    if any(part.too_large for part in parts):
        notes.append("This template is too large to convert, so it appears as plain text. Rewrite it in Liquid.")
    if not _text(subject).strip():
        notes.append("This template has no subject in Braze. Add one before you send it.")
    if not _text(body).strip() and _text(plaintext).strip():
        notes.append("This template has only a plain text body in Braze. Add an HTML version in PostHog.")
    if app_values := [name for part in parts for name in part.app_values]:
        notes.append(
            f"Your app passes {_listed(app_values)} as trigger properties when it sends this email through Braze's API. "
            "Pass them as variables when it sends through PostHog. A broadcast or workflow doesn't pass them, so they "
            "print empty there."
        )
    return ConvertedTemplate(
        subject=parts[0].text,
        html=parts[1].text,
        text=parts[2].text,
        preheader=parts[3].text,
        notes=tuple(notes),
        has_content=bool(_text(body).strip() or _text(plaintext).strip()),
    )


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _listed(names: Iterable[str]) -> str:
    unique = list(dict.fromkeys(names))
    more = f" and {len(unique) - _MAX_NOTED} more" if len(unique) > _MAX_NOTED else ""
    return ", ".join(unique[:_MAX_NOTED]) + more
