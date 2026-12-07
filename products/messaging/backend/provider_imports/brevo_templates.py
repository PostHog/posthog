"""Turns Brevo's template language into PostHog's Liquid, and says what did not carry over.

Brevo's language reads like Django's: `{{ contact.FIRSTNAME }}` prints a contact attribute, `{{ params.ORDER_ID }}` a
value the app sends with a transactional email, `{{ x | default:"there" }}` adds a fallback, and `{% if %}`,
`{% elif %}`, `{% else %}` and `{% endif %}` choose what a recipient sees. `{{ unsubscribe }}` and
`{{ update_profile }}` print Brevo's links.

Each tag converts on its own. A tag PostHog can't convert stays exactly as written and is named in a note, so a person
decides what it becomes. Conditions convert only when every condition in the text converts and they nest correctly,
because a half-converted condition would change which parts a recipient sees.
"""

import re
from collections.abc import Iterable

from posthog.dataclasses import frozen

from products.messaging.backend.provider_imports.html_context import HtmlContext

_MAX_NOTED_TAGS = 5
# Tag bodies are capped, and stop at the next opening, so an unclosed tag can't swallow a real one after it. The last
# alternative catches that unclosed opening, which Liquid would otherwise refuse to parse.
_TAG = re.compile(r"\{\{((?:(?!\{[{%]).){0,500}?)\}\}|\{%((?:(?!\{[{%]).){0,500}?)%\}|\{\{|\{%", re.DOTALL)
_OPENING = re.compile(r"\{[{%]")
# Liquid reads `size`, `first` and `last` as properties of any list or object, where Brevo finds nothing.
_SEGMENT = r"(?!(?:size|first|last)\b)[A-Za-z_][\w-]{0,99}"
_CONTACT_PATH = re.compile(rf"contact\.({_SEGMENT})")
_PARAMS_PATH = re.compile(rf"params\.({_SEGMENT}(?:\.{_SEGMENT}){{0,4}})")
# A quoted value Liquid reads the same way Brevo does: no tag openings, backslashes or HTML entities in it.
_STRING = re.compile(r"\"([^\"{}%\\&]{0,500})\"|'([^'{}%\\&]{0,500})'")
_FILTER = re.compile(r"\s*([a-z_]+)\s*(?::\s*(.*?))?\s*")
_UNSUBSCRIBE = "unsubscribe"
_PREFERENCES = "update_profile"
# Brevo's default contact attributes, read from the person properties the contacts step fills. Brevo accounts set up
# in French name them NOM and PRENOM.
PERSON_PROPERTIES = {
    "EMAIL": "email",
    "FIRSTNAME": "first_name",
    "PRENOM": "first_name",
    "LASTNAME": "last_name",
    "NOM": "last_name",
}


def property_name(attribute: str) -> str:
    return PERSON_PROPERTIES.get(attribute.upper(), attribute)


@frozen
class ConvertedText:
    text: str
    contact_attributes: tuple[str, ...] = ()
    params: tuple[str, ...] = ()
    unsupported: tuple[str, ...] = ()
    has_conditions: bool = False
    preferences_link: bool = False


@frozen
class ConvertedEmail:
    subject: str
    html: str
    notes: tuple[str, ...] = ()
    send_notes: tuple[str, ...] = ()


@frozen
class _Value:
    liquid: str
    contact_attribute: str | None = None
    param: str | None = None


def convert_text(text: str | None, *, is_html: bool = False) -> ConvertedText:
    if not text:
        return ConvertedText(text="")
    return _Converter(text.replace("\x00", ""), is_html=is_html).convert()


def convert_email(subject: str | None, html: str | None) -> ConvertedEmail:
    parts = (convert_text(subject), convert_text(html, is_html=True))
    notes: list[str] = []
    send_notes: list[str] = []
    if unsupported := list(dict.fromkeys(tag for part in parts for tag in part.unsupported)):
        notes.append(
            f"PostHog can't convert {_shown(unsupported)}, so it stays as written. Replace it with Liquid or remove it."
            if len(unsupported) == 1
            else f"PostHog can't convert {_shown(unsupported)}, so they stay as written. Replace them with Liquid or "
            "remove them."
        )
    if any(part.has_conditions for part in parts):
        notes.append("PostHog converted the if conditions to Liquid. Send yourself a test to check each one.")
    if any(part.preferences_link for part in parts):
        notes.append("{{ update_profile }} now opens the PostHog preferences page.")
    if not (subject or "").strip():
        notes.append("This email has no subject in Brevo. Add one before you send it.")
    attributes = [
        name
        for name in dict.fromkeys(name for part in parts for name in part.contact_attributes)
        if name.upper() != "EMAIL"
    ]
    if attributes:
        properties = [
            name if name.upper() not in PERSON_PROPERTIES else f"{property_name(name)} ({name} in Brevo)"
            for name in attributes
        ]
        send_notes.append(f"Set these person properties on your people or change the template: {_shown(properties)}.")
    if params := list(dict.fromkeys(name for part in parts for name in part.params)):
        send_notes.append(
            f"Brevo fills {_shown(params)} from the params your app sends. Send the same values as variables when "
            "you send this through PostHog."
        )
    return ConvertedEmail(subject=parts[0].text, html=parts[1].text, notes=tuple(notes), send_notes=tuple(send_notes))


def _shown(items: list[str]) -> str:
    shown = ", ".join(items[:_MAX_NOTED_TAGS])
    return f"{shown} and {len(items) - _MAX_NOTED_TAGS} more" if len(items) > _MAX_NOTED_TAGS else shown


class _Converter:
    def __init__(self, text: str, *, is_html: bool) -> None:
        self.text = text
        self.html = HtmlContext() if is_html else None
        self._fed = 0
        self.contact_attributes: list[str] = []
        self.params: list[str] = []
        self.unsupported: list[str] = []
        self.preferences_link = False

    def convert(self) -> ConvertedText:
        matches = list(_TAG.finditer(self.text))
        conditions = self._conditions(matches)
        out: list[str] = []
        cursor = 0
        for match in matches:
            self._feed(match.start())
            liquid = conditions.get(match.start())
            if liquid is None and match.group(1) is not None:
                liquid = self._output(match.group(1))
            if liquid is None:
                self.unsupported.append(match.group(0))
                self._feed(match.end())
                continue
            if self.html is not None and match.start() not in conditions:
                self.html.feed("x")
            self._fed = match.end()
            _append(out, _literal(self.text[cursor : match.start()]))
            _append(out, liquid)
            cursor = match.end()
        _append(out, _literal(self.text[cursor:]))
        return ConvertedText(
            text="".join(out),
            contact_attributes=tuple(dict.fromkeys(self.contact_attributes)),
            params=tuple(dict.fromkeys(self.params)),
            unsupported=tuple(dict.fromkeys(self.unsupported)),
            has_conditions=bool(conditions),
            preferences_link=self.preferences_link,
        )

    def _feed(self, end: int) -> None:
        if self.html is not None:
            self.html.feed(self.text[self._fed : end])
        self._fed = end

    def _output(self, body: str) -> str | None:
        # In HTML, a value goes only where Liquid's escaping keeps it inside: page text, or a quoted attribute that
        # isn't a script, style or URL list. Anywhere else, such as an unquoted attribute, the tag stays as written.
        where = None if self.html is None else self.html.where()
        if self.html is not None and (
            self.html.untrusted
            or not (where in ("text", "title") or (where == "value" and self.html.plain_attribute()))
        ):
            return None
        head, *filters = _split_filters(body)
        head = head.strip()
        if head == _UNSUBSCRIBE and not filters:
            return "{{ unsubscribe_url }}"
        if head == _PREFERENCES and not filters:
            self.preferences_link = True
            return "{{ unsubscribe_url }}"
        value = self._value(head)
        if value is None:
            return None
        # Anyone with the project token can set their own person properties, so their HTML never goes into an email.
        # Unescaped HTML only goes into page text, where it can't end an attribute.
        converted_filters = _filters(filters, allows_raw=value.contact_attribute is None and where in (None, "text"))
        if converted_filters is None:
            return None
        self._record(value)
        return f"{{{{ {value.liquid}{converted_filters} }}}}"

    def _value(self, path: str) -> _Value | None:
        if contact := _CONTACT_PATH.fullmatch(path):
            name = contact.group(1)
            return _Value(liquid=f"person.properties.{property_name(name)}", contact_attribute=name)
        if params := _PARAMS_PATH.fullmatch(path):
            return _Value(liquid=f"variables.{params.group(1)}", param=params.group(1).split(".")[0])
        return None

    def _record(self, value: _Value) -> None:
        if value.contact_attribute:
            self.contact_attributes.append(value.contact_attribute)
        if value.param:
            self.params.append(value.param)

    def _conditions(self, matches: Iterable[re.Match[str]]) -> dict[int, str]:
        """The Liquid for each condition tag by its position, or nothing when any condition can't convert."""
        converted: dict[int, str] = {}
        recorded: list[_Value] = []
        open_has_else: list[bool] = []
        for match in matches:
            statement = match.group(2)
            if statement is None:
                continue
            keyword, _, argument = statement.strip().partition(" ")
            if keyword in ("if", "elif"):
                if keyword == "elif" and (not open_has_else or open_has_else[-1]):
                    return {}
                test = self._test(argument.strip(), recorded)
                if test is None:
                    return {}
                if keyword == "if":
                    open_has_else.append(False)
                converted[match.start()] = f"{{% {'if' if keyword == 'if' else 'elsif'} {test} %}}"
            elif keyword == "else":
                if argument.strip() or not open_has_else or open_has_else[-1]:
                    return {}
                open_has_else[-1] = True
                converted[match.start()] = "{% else %}"
            elif keyword == "endif":
                if argument.strip() or not open_has_else:
                    return {}
                open_has_else.pop()
                converted[match.start()] = "{% endif %}"
        if open_has_else:
            return {}
        for value in recorded:
            self._record(value)
        return converted

    def _test(self, argument: str, recorded: list[_Value]) -> str | None:
        negate = argument.startswith("not ")
        if negate:
            argument = argument[4:].strip()
        comparison = _comparison(argument)
        value = self._value(comparison.path)
        if value is None or (comparison.operator and negate):
            return None
        recorded.append(value)
        if comparison.operator is None:
            # Brevo treats an empty string, false and 0 as false, where Liquid treats all but false as true. The contacts
            # step stores an attribute as text, so a person property can also hold "false" or "0" for those.
            falsy = ("false", '""', "0", '"false"', '"0"') if value.contact_attribute else ("false", '""', "0")
            if negate:
                return " or ".join([f"{value.liquid} == nil", *(f"{value.liquid} == {x}" for x in falsy)])
            return " and ".join([value.liquid, *(f"{value.liquid} != {x}" for x in falsy if x != "false")])
        string = _STRING.fullmatch(comparison.literal or "")
        if string is None:
            # A number compares differently once the contacts step stores it as text, so it stays as written.
            return None
        quoted = string.group(1) if string.group(1) is not None else string.group(2)
        operator = comparison.operator
        return f'{value.liquid} {operator} "{quoted}"' if '"' not in quoted else f"{value.liquid} {operator} '{quoted}'"


@frozen
class _Comparison:
    path: str
    operator: str | None = None
    literal: str | None = None


def _comparison(argument: str) -> _Comparison:
    for operator in ("==", "!="):
        left, separator, right = argument.partition(operator)
        if separator:
            return _Comparison(path=left.strip(), operator=operator, literal=right.strip())
    return _Comparison(path=argument)


def _split_filters(body: str) -> list[str]:
    """Splits `value | filter:"a|b" | other` at each `|` outside quotes."""
    parts: list[str] = []
    current: list[str] = []
    quote = ""
    for character in body:
        if quote:
            if character == quote:
                quote = ""
        elif character in "\"'":
            quote = character
        elif character == "|":
            parts.append("".join(current))
            current = []
            continue
        current.append(character)
    parts.append("".join(current))
    return parts


def _filters(filters: list[str], *, allows_raw: bool) -> str | None:
    out = ""
    for source in filters:
        match = _FILTER.fullmatch(source)
        if match is None:
            return None
        name, argument = match.group(1), match.group(2)
        if name == "default" and argument is not None:
            string = _STRING.fullmatch(argument)
            if string is None:
                return None
            quoted = string.group(1) if string.group(1) is not None else string.group(2)
            out += f' | default: "{quoted}"' if '"' not in quoted else f" | default: '{quoted}'"
        elif name in ("upper", "lower") and argument is None:
            out += " | upcase" if name == "upper" else " | downcase"
        elif name == "safe" and argument is None:
            # Brevo escapes a value for HTML unless it's marked safe.
            if allows_raw:
                out += " | raw"
        else:
            return None
    return out


def _append(out: list[str], chunk: str) -> None:
    """Adds a chunk, so a `{` that ends one chunk and a `{` or `%` that starts the next never join into a Liquid tag."""
    if not chunk:
        return
    if out and out[-1].endswith("{") and chunk[0] in "{%":
        out[-1] = out[-1][:-1] + '{{ "{" }}'
    out.append(chunk)


def _literal(text: str) -> str:
    # Only the openings are Liquid, so text outside them prints exactly as written.
    return _OPENING.sub(lambda opening: f'{{{{ "{opening.group(0)}" }}}}', text)
