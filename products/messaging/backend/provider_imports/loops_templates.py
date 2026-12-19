"""Turns a Loops email, written in LMX, into HTML with PostHog's Liquid, and says what did not carry over.

LMX is the XML markup Loops returns for an email's body: https://loops.so/docs/creating-emails/lmx. Only the tags and
attributes listed there become HTML, and every value is escaped, so nothing in an imported email runs as markup or
Liquid that the author didn't write as a variable.

Variables come in two spellings, the LMX one (`{contact.firstName}`, `{data.resetLink}`) and the editor one
(`{firstName}`, `{DATA_VARIABLE:resetLink}`). Data variables become the variables an app passes when it sends. Contact
properties become person properties in a campaign, and variables under `contact` in a transactional email, because a send
through the API can't read people.
"""

import re
import html
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any, Literal

# nosemgrep: python.lang.security.use-defused-xml.use-defused-xml (type only, all parsing goes through defusedxml)
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as ElementTree
from defusedxml.common import DefusedXmlException

from posthog.dataclasses import frozen

EmailKind = Literal["transactional", "campaign"]

# Loops caps an email well under this. A bigger body is malformed, and parsing it would hold the import worker.
MAX_LMX_CHARS = 500_000
# Liquid copies a fallback into every place its variable appears, so a small body with long fallbacks can still grow past
# what a send renders.
MAX_VARIABLE_CHARS = MAX_LMX_CHARS
# Each level of blocks costs several Python frames to render, so a deeper body would pass the recursion limit.
MAX_DEPTH = 50
TOO_LARGE_NOTE = "This email is too large to convert. Copy its content from Loops by hand."
_MAX_NOTED = 5
# Doubled braces are another tool's syntax pasted into Loops, which Loops prints as text, so they aren't variables.
_VARIABLE = re.compile(r"(?<!\{)\{\s*([A-Za-z_][\w.:\[\]-]{0,200})\s*\}(?!\})")
_NAME = re.compile(r"^[A-Za-z_][\w-]*$")
# Loops' default contact properties, read from the person properties the other importers fill.
_PERSON_PROPERTIES = {"firstName": "first_name", "lastName": "last_name", "email": "email"}
_LINK_SCHEME = re.compile(r"^(?:https?:|mailto:|tel:)", re.IGNORECASE)
_IMAGE_SCHEME = re.compile(r"^https?:", re.IGNORECASE)
_ANY_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
# Browsers drop these characters before they read a URL's scheme, so `java\nscript:` opens as `javascript:`.
_IGNORED_IN_URL = re.compile(r"[\x00-\x20\x7f]")
_NUMERIC = re.compile(r"^-?\d{1,15}(?:\.\d{1,15})?$")
# Section conditions from https://loops.so/docs/creating-emails/lmx. Each maps to a Liquid comparison of the variable,
# and the ones that take an `ifValue` compare it as text or as a number.
_TEXT_COMPARISONS = {"equal": "==", "not_equal": "!=", "contains": "contains"}
_NUMBER_COMPARISONS = {"numeric_equal": "==", "numeric_not_equal": "!=", "greater_than": ">", "less_than": "<"}
# Loops hides a section whose variable is missing, whatever the condition, so every test also checks it's present.
_NO_VALUE_COMPARISONS = {
    "not_empty": "{0} != blank",
    "empty": "{0} != nil and {0} == blank",
    "true": "{0} == true",
    "false": "{0} == false",
}
_ALIGN = {"left", "center", "right"}
_COLOR = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_NUMBER = re.compile(r"^\d{1,4}$")
_HEADINGS = {"H1": "h1", "H2": "h2", "H3": "h3"}
_ICON_LABELS = {
    "facebook": "Facebook",
    "github": "GitHub",
    "instagram": "Instagram",
    "linkedin": "LinkedIn",
    "tiktok": "TikTok",
    "x-twitter": "X",
    "twitter": "Twitter",
    "youtube": "YouTube",
}
_INLINE = {"Strong": "strong", "Em": "em", "Underline": "u", "Code": "code", "Strike": "s"}


@frozen
class ConvertedEmail:
    subject: str
    preview_text: str
    html: str
    notes: tuple[str, ...]


@frozen
class _Resolved:
    path: str
    # A ` | default: ...` filter, or empty.
    default: str = ""


@frozen
class _SectionTags:
    opening: str
    closing: str


class _TooLarge(Exception):
    pass


class _Variables:
    """Rewrites `{...}` variables to Liquid, collecting what the notes need to say."""

    def __init__(self, message: Mapping[str, Any], kind: EmailKind) -> None:
        self.kind = kind
        self.contact_fallbacks = _string_map(message.get("contactPropertiesFallbacks"))
        self.data_fallbacks = _string_map(message.get("dataVariablesFallbacks"))
        self.data: list[str] = []
        self.contact: list[str] = []
        self.unsupported: list[str] = []
        self.dropped_fallbacks: list[str] = []
        self.unsafe_fallbacks: list[str] = []
        self.loop_items: dict[str, str] = {}
        self._chars = 0

    def text(self, value: str, *, is_html: bool = True) -> str:
        """`value` with its variables in Liquid, escaped as HTML unless it's a header such as the subject."""
        out: list[str] = []
        position = 0
        for match in _VARIABLE.finditer(value):
            out.append(_escaped(value[position : match.start()], is_html))
            out.append(self.variable(match.group(1), match.group(0), is_html))
            position = match.end()
        out.append(_escaped(value[position:], is_html))
        return "".join(out)

    def variable(
        self,
        name: str,
        original: str,
        is_html: bool = True,
        fallback_allowed: Callable[[str], bool] | None = None,
    ) -> str:
        resolved = self.path(name, fallback_allowed)
        if resolved is None:
            self.unsupported.append(original)
            return _escaped(original, is_html)
        tag = f"{{{{ {resolved.path}{resolved.default} }}}}"
        self._chars += len(tag)
        if self._chars > MAX_VARIABLE_CHARS:
            raise _TooLarge
        return tag

    def path(self, name: str, fallback_allowed: Callable[[str], bool] | None = None) -> _Resolved | None:
        """The Liquid path for a variable and its ` | default:` filter, or None when it has no PostHog equivalent."""
        prefix, _, rest = name.partition(".") if "." in name else ("", "", name)
        if name.startswith("DATA_VARIABLE:"):
            prefix, rest = "data", name.removeprefix("DATA_VARIABLE:")
        if prefix == "data" and "[]." in rest:
            array, _, field = rest.partition("[].")
            item = self.loop_items.get(array)
            return _Resolved(path=f"{item}.{field}") if item and _NAME.match(field) else None
        if prefix == "system" and rest == "unsubscribe_link":
            return _Resolved(path="unsubscribe_url")
        if not _NAME.match(rest):
            return None
        if prefix == "data":
            self.data.append(rest)
            return _Resolved(
                path=f"variables.{rest}", default=self._default(rest, self.data_fallbacks, fallback_allowed)
            )
        if prefix in ("contact", ""):
            self.contact.append(rest)
            path = (
                f"variables.contact.{rest}"
                if self.kind == "transactional"
                else f"person.properties.{_PERSON_PROPERTIES.get(rest, rest)}"
            )
            return _Resolved(path=path, default=self._default(rest, self.contact_fallbacks, fallback_allowed))
        return None

    def _default(self, name: str, fallbacks: Mapping[str, str], allowed: Callable[[str], bool] | None) -> str:
        fallback = fallbacks.get(name)
        if not fallback:
            return ""
        literal = _liquid_string(fallback)
        if literal is None:
            self.dropped_fallbacks.append(name)
            return ""
        if allowed is not None and not allowed(fallback):
            self.unsafe_fallbacks.append(name)
            return ""
        return f" | default: {literal}"


def _escaped(text: str, is_html: bool = True) -> str:
    if is_html:
        # Braces become entities, so text on either side of a tag can't join into a Liquid opening.
        return html.escape(text, quote=True).replace("{", "&#123;").replace("}", "&#125;")
    return re.sub(r"\{\{|\{%", lambda match: f"{{{{ '{match.group(0)}' }}}}", text)


def _liquid_string(value: str) -> str | None:
    # Kept inside single quotes, in text and in a double-quoted attribute, so a value needing escapes is dropped.
    if re.search(r"""['"\\<>&\x00-\x1f\x7f]|\{[{%]|[}%]\}""", value):
        return None
    return f"'{value}'"


def _opens_with(text: str, scheme: re.Pattern[str], *, after_variable: bool) -> bool:
    """Whether a URL that starts with `text` has a scheme `scheme` allows. Text after a variable may be a path instead."""
    compact = _IGNORED_IN_URL.sub("", text)
    if scheme.match(compact):
        return True
    return after_variable and not _ANY_SCHEME.match(compact)


def _string_map(value: Any) -> dict[str, str]:
    return {str(key): str(item) for key, item in value.items()} if isinstance(value, dict) else {}


class _Renderer:
    def __init__(self, variables: _Variables) -> None:
        self.variables = variables
        self.components = 0
        self.conditions = 0
        self.uncertain_conditions = 0
        self.loops = 0
        self.unknown_tags: list[str] = []
        self.unsafe_links = 0
        self.dropped_images = 0
        self._untracked_sections = 0

    def blocks(self, element: Element) -> str:
        return "".join(self.block(child) for child in element)

    def block(self, element: Element) -> str:
        tag = element.tag
        style = _block_style(element)
        if tag == "Style":
            return ""
        if tag in _HEADINGS or tag in ("Paragraph", "Quote"):
            name = _HEADINGS.get(tag) or ("p" if tag == "Paragraph" else "blockquote")
            return f"<{name}{style}>{self.inline(element)}</{name}>"
        if tag == "CodeBlock":
            return f"<pre{style}><code>{_escaped(''.join(element.itertext()))}</code></pre>"
        if tag == "Button":
            return self._button(element)
        if tag == "Image":
            return self._image(element)
        if tag == "Divider":
            return f"<hr{style} />"
        if tag in ("OrderedList", "UnorderedList"):
            name = "ol" if tag == "OrderedList" else "ul"
            items = "".join(
                f"<li{_block_style(item)}>{self.inline(item)}</li>" for item in element if item.tag == "ListItem"
            )
            return f"<{name}{style}>{items}</{name}>"
        if tag == "Columns":
            return self._columns(element)
        if tag == "Section":
            return self._section(element)
        if tag == "For":
            return self._loop(element)
        if tag == "Icons":
            return self._icons(element)
        if tag == "Component":
            # The API sends a saved component's blocks inside it. One that arrives empty can't be copied.
            if len(element):
                return f"<div{_padding_style(element)}>{self.blocks(element)}</div>"
            self.components += 1
            return ""
        self.unknown_tags.append(tag)
        return f"<div>{self.inline(element)}</div>"

    def inline(self, element: Element) -> str:
        out = [self.variables.text(element.text or "")]
        for child in element:
            out.append(self._inline_child(child))
            out.append(self.variables.text(child.tail or ""))
        return "".join(out)

    def _inline_child(self, element: Element) -> str:
        tag = element.tag
        if tag == "Br":
            return "<br />"
        color = _color_style(element.get("textColor"))
        if tag in _INLINE:
            return f"<{_INLINE[tag]}{color}>{self.inline(element)}</{_INLINE[tag]}>"
        if tag == "Text":
            return f"<span{color}>{self.inline(element)}</span>"
        if tag == "Link":
            return f"<a {self._link(element)}{color}>{self.inline(element)}</a>"
        if tag in _HEADINGS or tag in ("Paragraph", "Quote", "Section", "Columns", "Image", "Button", "Divider"):
            return self.block(element)
        self.unknown_tags.append(tag)
        return self.inline(element)

    def _link(self, element: Element) -> str:
        """The `href` attribute for an element's link, marked so a send doesn't track clicks when Loops didn't."""
        url = self._url(element.get("href"), _LINK_SCHEME)
        if url is None:
            self.unsafe_links += 1
        # Loops never tracks clicks in transactional emails, whose links can carry one-time tokens.
        untracked = (
            self.variables.kind == "transactional" or element.get("notrack") == "true" or self._untracked_sections
        )
        return f'href="{url or "#"}"' + (" data-ph-no-track" if untracked else "")

    def _url(self, value: str | None, scheme: re.Pattern[str]) -> str | None:
        """`value` with its variables in Liquid, or None when it can start with a scheme `scheme` doesn't allow.

        When the app leaves out the variables a URL starts with, their fallbacks or the text after them start the URL
        instead, so those must pass too. A value the app passes is its own choice, like a link it writes itself.
        """
        value = (value or "").strip()
        out: list[str] = []
        position = 0
        opening = True
        for match in _VARIABLE.finditer(value):
            literal = value[position : match.start()]
            if opening and _IGNORED_IN_URL.sub("", literal):
                if not _opens_with(literal, scheme, after_variable=position > 0):
                    return None
                opening = False
            allowed = partial(_opens_with, scheme=scheme, after_variable=False) if opening else None
            out.append(_escaped(literal))
            out.append(self.variables.variable(match.group(1), match.group(0), fallback_allowed=allowed))
            position = match.end()
        rest = value[position:]
        if opening and _IGNORED_IN_URL.sub("", rest) and not _opens_with(rest, scheme, after_variable=position > 0):
            return None
        out.append(_escaped(rest))
        return "".join(out)

    def _button(self, element: Element) -> str:
        styles = ["display:inline-block", "padding:12px 20px", "text-decoration:none", "border-radius:4px"]
        if _COLOR.match(element.get("bgColor") or ""):
            styles.append(f"background-color:{element.get('bgColor')}")
        if _COLOR.match(element.get("textColor") or ""):
            styles.append(f"color:{element.get('textColor')}")
        link = f'<a {self._link(element)} style="{";".join(styles)}">{self.inline(element)}</a>'
        return f"<p{_align_style(element)}>{link}</p>"

    def _image(self, element: Element) -> str:
        # `src` is a placeholder Loops hosts, and `dynamicSrc` holds the per-recipient address when there is one.
        src = self._url(element.get("dynamicSrc") or element.get("src"), _IMAGE_SCHEME)
        if src is None:
            self.dropped_images += 1
        if not src:
            return ""
        width = element.get("width") or ""
        width_attr = f' width="{width}"' if _NUMBER.match(width) else ""
        alt = self.variables.text(element.get("alt") or "")
        image = f'<img src="{src}" alt="{alt}"{width_attr} style="max-width:100%;height:auto" />'
        if element.get("href"):
            image = f"<a {self._link(element)}>{image}</a>"
        return f"<p{_align_style(element)}>{image}</p>"

    def _columns(self, element: Element) -> str:
        columns = [child for child in element if child.tag == "ColumnItem"]
        widths = [part.strip() for part in (element.get("widths") or "").split(",")]
        cells = "".join(
            f'<td valign="top"{_width(widths[index] if index < len(widths) else "")}>{self.blocks(column)}</td>'
            for index, column in enumerate(columns)
        )
        return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{cells}</tr></table>'

    def _section(self, element: Element) -> str:
        untracked = element.get("notrack") == "true"
        self._untracked_sections += untracked
        body = f"<div{_block_style(element)}>{self.blocks(element)}</div>"
        self._untracked_sections -= untracked
        condition = (element.get("if") or "").strip()
        if not condition:
            return body
        self.conditions += 1
        match = _VARIABLE.fullmatch(condition)
        resolved = self.variables.path(match.group(1)) if match else None
        wrapper = (
            _condition(
                resolved.path,
                element.get("ifOperation") or "not_empty",
                element.get("ifValue") or "",
                f"condition_text_{self.conditions}",
            )
            if resolved
            else None
        )
        if wrapper is None:
            self.uncertain_conditions += 1
            # Loops shows the section only to some recipients, so it stays hidden until the condition is added back.
            return f"{{% if false %}}{body}{{% endif %}}"
        return f"{wrapper.opening}{body}{wrapper.closing}"

    def _loop(self, element: Element) -> str:
        match = _VARIABLE.fullmatch((element.get("variable") or "").strip())
        name = match.group(1).removeprefix("data.").removeprefix("DATA_VARIABLE:") if match else ""
        if not _NAME.match(name):
            self.variables.unsupported.append(element.get("variable") or "<For>")
            return self.blocks(element)
        self.loops += 1
        self.variables.data.append(name)
        item = f"item_{self.loops}"
        outer_item = self.variables.loop_items.get(name)
        self.variables.loop_items[name] = item
        body = self.blocks(element)
        if outer_item is None:
            del self.variables.loop_items[name]
        else:
            self.variables.loop_items[name] = outer_item
        # Loops shows at most 100 items of a list.
        return f"{{% for {item} in variables.{name} limit: 100 %}}{body}{{% endfor %}}"

    def _icons(self, element: Element) -> str:
        links = [
            f"<a {self._link(icon)}>{_escaped(_icon_label(icon.get('name') or ''))}</a>"
            for icon in element
            if icon.tag == "Icon"
        ]
        return f"<p{_align_style(element)}>{' | '.join(links)}</p>"


def _icon_label(name: str) -> str:
    # Loops names icons after Font Awesome, such as square-x-twitter.
    network = re.sub(r"^(?:square|circle)-", "", name)
    return _ICON_LABELS.get(network) or network.replace("-", " ").capitalize() or "Link"


def _condition(path: str, operation: str, value: str, text_name: str) -> _SectionTags | None:
    """The Liquid tags around a section shown on this condition, or None when the condition can't be converted.

    Loops compares text conditions as text, so a number sent for the variable is captured as text first.
    """
    if operation in _NO_VALUE_COMPARISONS:
        return _SectionTags(
            opening=f"{{% if {_NO_VALUE_COMPARISONS[operation].format(path)} %}}", closing="{% endif %}"
        )
    if operation in _NUMBER_COMPARISONS:
        if not _NUMERIC.match(value.strip()):
            return None
        return _SectionTags(
            opening=f"{{% if {path} != nil and {path} {_NUMBER_COMPARISONS[operation]} {value.strip()} %}}",
            closing="{% endif %}",
        )
    literal = _liquid_string(value)
    if literal is None:
        return None
    # Raw, so the comparison sees the text a sender wrote rather than its HTML escape.
    as_text = f"{{% capture {text_name} %}}{{{{ {path} | raw }}}}{{% endcapture %}}"
    if operation == "not_contains":
        return _SectionTags(
            opening=f"{as_text}{{% if {path} != nil %}}{{% unless {text_name} contains {literal} %}}",
            closing="{% endunless %}{% endif %}",
        )
    if operation in _TEXT_COMPARISONS:
        return _SectionTags(
            opening=f"{as_text}{{% if {path} != nil and {text_name} {_TEXT_COMPARISONS[operation]} {literal} %}}",
            closing="{% endif %}",
        )
    return None


def _width(percent: str) -> str:
    return f' width="{percent}%"' if _NUMBER.match(percent) else ""


def _align_style(element: Element) -> str:
    align = element.get("align")
    return f' style="text-align:{align}"' if align in _ALIGN else ""


def _color_style(color: str | None) -> str:
    return f' style="color:{color}"' if color and _COLOR.match(color) else ""


def _block_style(element: Element) -> str:
    styles = []
    if (align := element.get("align")) in _ALIGN:
        styles.append(f"text-align:{align}")
    if _COLOR.match(color := element.get("blockColor") or ""):
        styles.append(f"background-color:{color}")
    if _NUMBER.match(size := element.get("fontSize") or ""):
        styles.append(f"font-size:{size}px")
    return f' style="{";".join(styles)}"' if styles else ""


def _padding_style(element: Element) -> str:
    styles = [
        f"{side}:{value}px"
        for side, attribute in (("padding-top", "paddingTop"), ("padding-bottom", "paddingBottom"))
        if _NUMBER.match(value := element.get(attribute) or "")
    ]
    return f' style="{";".join(styles)}"' if styles else ""


def _shown(items: list[str]) -> str:
    unique = list(dict.fromkeys(items))
    shown = ", ".join(unique[:_MAX_NOTED])
    return f"{shown} and {len(unique) - _MAX_NOTED} more" if len(unique) > _MAX_NOTED else shown


def _wrapped(body: str, style: Element | None) -> str:
    background = style.get("backgroundColor") if style is not None else None
    body_color = style.get("bodyColor") if style is not None else None
    outer = f"background-color:{background};" if background and _COLOR.match(background) else ""
    inner = f"background-color:{body_color};" if body_color and _COLOR.match(body_color) else ""
    return (
        f'<div style="{outer}padding:24px 0">'
        f'<div style="{inner}max-width:600px;margin:0 auto;padding:24px;font-family:Arial,sans-serif">{body}</div></div>'
    )


def _depth(root: Element) -> int:
    deepest = 0
    pending = [(root, 0)]
    while pending:
        element, depth = pending.pop()
        deepest = max(deepest, depth)
        pending.extend((child, depth + 1) for child in element)
    return deepest


def convert_email(message: Mapping[str, Any], kind: EmailKind) -> ConvertedEmail:
    """The email's subject, preview text and HTML in Liquid, with notes on anything to review."""
    try:
        return _convert(message, kind)
    except _TooLarge:
        return ConvertedEmail(subject="", preview_text="", html="", notes=(TOO_LARGE_NOTE,))


def _convert(message: Mapping[str, Any], kind: EmailKind) -> ConvertedEmail:
    variables = _Variables(message, kind)
    subject = variables.text(str(message.get("subject") or ""), is_html=False)
    # Sends insert the preheader into the HTML as it is.
    preview_text = variables.text(str(message.get("previewText") or ""))
    notes: list[str] = []
    lmx = str(message.get("lmx") or "")
    body = ""
    renderer = _Renderer(variables)
    style: Element | None = None
    if not lmx.strip():
        notes.append("This email has no content in Loops yet. Add it here.")
    elif len(lmx) > MAX_LMX_CHARS:
        notes.append(TOO_LARGE_NOTE)
    else:
        try:
            root = ElementTree.fromstring(f"<Root>{lmx}</Root>")
        except (ElementTree.ParseError, DefusedXmlException):
            root = None
            notes.append("PostHog couldn't read this email's content. Copy it from Loops by hand.")
        if root is not None and _depth(root) > MAX_DEPTH:
            root = None
            notes.append("This email's blocks are nested too deeply for PostHog to read. Copy it from Loops by hand.")
        if root is not None:
            style = root.find("Style")
            try:
                body = renderer.blocks(root)
            except _TooLarge:
                notes.append(TOO_LARGE_NOTE)
    _render_notes(renderer, variables, kind, notes)
    return ConvertedEmail(
        subject=subject,
        preview_text=preview_text,
        html=_wrapped(body, style) if body else "",
        notes=(*notes, *_send_notes(variables, kind)),
    )


def _render_notes(renderer: _Renderer, variables: _Variables, kind: EmailKind, notes: list[str]) -> None:
    note = notes.append
    if renderer.components:
        note("This email uses saved components from Loops, which PostHog can't copy. Add that content here.")
    if renderer.uncertain_conditions:
        note("Some sections have a condition PostHog can't convert, so PostHog hid them. Add the condition in Liquid.")
    elif renderer.conditions:
        note("PostHog converted the conditional sections. Send yourself a test to check each one.")
    if renderer.loops:
        note("PostHog converted the repeated blocks to a Liquid loop. Send yourself a test with a list.")
    if renderer.unknown_tags:
        note(f"PostHog doesn't know the Loops blocks {_shown(renderer.unknown_tags)}, so they show as plain text.")
    if variables.unsafe_fallbacks:
        note(
            f"PostHog removed the fallback for {_shown(variables.unsafe_fallbacks)}, because a link or image can't "
            "start with it. Add a default again in Liquid."
        )
    if renderer.unsafe_links:
        note("Some links didn't start with http, https, mailto or tel, so PostHog removed them. Add them again.")
    if renderer.dropped_images:
        note("Some images didn't have an http or https address, so PostHog removed them. Add them again.")
    if variables.unsupported:
        note(f"PostHog can't convert {_shown(variables.unsupported)}, so it shows as plain text. Rewrite it in Liquid.")
    if variables.dropped_fallbacks:
        note(
            f"The fallback for {_shown(variables.dropped_fallbacks)} has characters PostHog can't keep. "
            "Add it again in Liquid."
        )
    if kind == "campaign":
        note("Loops added its own footer when it sent this campaign. Add an unsubscribe link before you send it.")


def _send_notes(variables: _Variables, kind: EmailKind) -> list[str]:
    send_notes: list[str] = []
    contact = list(dict.fromkeys(variables.contact))
    if kind == "campaign" and (custom := [name for name in contact if name not in _PERSON_PROPERTIES]):
        send_notes.append(f"Set these person properties on your people or change the email: {_shown(custom)}.")
    if kind == "transactional" and contact:
        send_notes.append(
            f"Loops read {_shown(contact)} from the contact. A transactional send can't read people, so pass them in "
            f'the send\'s variables under contact, for example "contact": {{"{contact[0]}": ...}}.'
        )
        if "contact" in variables.data:
            send_notes.append("This email also has a data variable named contact. Rename it here and in your app.")
    if kind == "transactional":
        if missing := [name for name in dict.fromkeys(variables.data) if name not in variables.data_fallbacks]:
            send_notes.append(
                f"Loops refuses to send without {_shown(missing)} unless it's optional. PostHog sends with a blank "
                "value instead, so always pass a value or add a default."
            )
    return send_notes
