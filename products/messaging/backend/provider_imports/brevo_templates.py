"""Turns Brevo's template language into PostHog's Liquid, and says what did not carry over.

Brevo's language reads like Django's: `{{ contact.FIRSTNAME }}` prints a contact attribute, `{{ params.ORDER_ID }}` a
value the app sends with a transactional email, `{{ x | default:"there" }}` adds a fallback, and `{% if %}`,
`{% elif %}`, `{% else %}` and `{% endif %}` choose what a recipient sees. `{{ unsubscribe }}` and
`{{ update_profile }}` print Brevo's links.

Each tag converts on its own. A tag PostHog can't convert shows as text, without its filter arguments, and is named in
a note, so a person decides what it becomes. A condition shows its section only to some recipients, so when one can't
convert, its whole section stays hidden until a person adds the condition back in Liquid, and so does a block such as
`{% for %}` or `{% filter %}`. A `{% comment %}` block prints nothing, and a `{% verbatim %}` block prints its content
as it is.
"""

import re
import html
import bisect
from collections.abc import Iterable, Iterator
from dataclasses import field

from posthog.dataclasses import frozen

from products.messaging.backend.provider_imports.html_context import HtmlContext, Place

_MAX_NOTED_TAGS = 5
# Tag bodies are capped, and stop at the next opening outside quotes, so an unclosed tag can't swallow a real one after
# it. The cap also bounds how far each opening is read.
_MAX_TAG_BODY = 500
# Each tag is kept until the text is written out, so a template with more tags than this isn't converted at all.
MAX_TAGS = 5000
_OPENING = re.compile(r"\{[{%]")
# Brevo also reads `{# ... #}` as a comment, which Liquid doesn't.
_TAG_OPENING = re.compile(r"\{[{%#]")
_MAX_COMMENT = 10_000
_BLOCK_END = re.compile(rf"\{{%-?\s*end(comment|verbatim)\b[^%]{{0,{_MAX_TAG_BODY}}}%\}}")
# Blocks that change how their content prints, which PostHog doesn't convert, so the whole block is hidden.
_HIDDEN_BLOCKS = frozenset({"for", "filter", "with", "autoescape", "spaceless", "ifchanged", "block"})
_BLOCKS = _HIDDEN_BLOCKS | {"comment", "verbatim"}
# Attributes a mail client only shows as text. Anyone with the project token can set their own person properties, so
# one of those goes into no other attribute, where it could name a URL the client fetches or opens.
_TEXT_ATTRIBUTES = frozenset({"title", "alt", "placeholder", "aria-label", "label", "summary", "value"})
# Liquid reads `size`, `first`, `last` and `length` as properties of any list or text, where Brevo finds nothing.
_SEGMENT = r"(?!(?:size|first|last|length)\b)[A-Za-z_][\w-]{0,99}"
_CONTACT_PATH = re.compile(rf"contact\.({_SEGMENT})")
_PARAMS_PATH = re.compile(rf"params\.({_SEGMENT}(?:\.{_SEGMENT}){{0,4}})")
# A quoted value Liquid reads the same way Brevo does: no tag openings, backslashes or HTML entities in it.
_STRING = re.compile(r"\"([^\"{}%\\&]{0,500})\"|'([^'{}%\\&]{0,500})'")
_FILTER_NAME = re.compile(r"[a-z_]+")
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
    hidden_conditions: tuple[str, ...] = ()
    preferences_link: bool = False
    dropped_unsubscribe: bool = False
    unconvertible: bool = False


@frozen
class ConvertedEmail:
    subject: str
    html: str
    notes: tuple[str, ...] = ()
    send_notes: tuple[str, ...] = ()
    # The email's tags can't be converted safely, so it has no usable content.
    unconvertible: bool = False


@frozen
class _Tag:
    start: int
    end: int
    source: str
    # The body of a `{{ }}` tag, or of a `{% %}` tag. Both are None for an opening that never closes.
    output: str | None = None
    statement: str | None = None
    # The keyword of a whole block, such as "comment", from its opening tag to its closing one.
    block: str = ""
    block_body: str = ""
    # Every tag of the block, its opening and closing ones included.
    inner: tuple["_Tag", ...] = ()

    @property
    def keyword(self) -> str:
        return _statement_parts(self.statement or "").keyword


@frozen
class _ConditionTag:
    # None shows the tag as text, inside a section that never shows.
    liquid: str | None
    branch: str
    # The block became `{% if false %}`, so none of its branches print.
    hidden: bool = False


@frozen(frozen=False)
class _Block:
    """One `{% if %}` up to its `{% endif %}`, which converts or hides as a whole."""

    opening: str
    tags: list[tuple[int, str, str]] = field(default_factory=list)
    recorded: list["_Value"] = field(default_factory=list)
    has_else: bool = False
    # The first tag that can't convert, which the note names.
    unconvertible: str | None = None


@frozen
class _Value:
    liquid: str
    contact_attribute: str | None = None
    param: str | None = None


def convert_text(
    text: str | None, *, is_html: bool = False, allows_raw: bool = True, transactional: bool = False
) -> ConvertedText:
    """`allows_raw` False keeps `safe` values escaped, for text the send puts into HTML as it is, like a preheader.
    `transactional` is for an email sent without the recipient's person properties or marketing preferences."""
    if not text:
        return ConvertedText(text="")
    converter = _Converter(
        text.replace("\x00", ""), is_html=is_html, allows_raw=allows_raw, transactional=transactional
    )
    return converter.convert()


def convert_email(subject: str | None, html: str | None, *, transactional: bool = False) -> ConvertedEmail:
    parts = (
        convert_text(subject, transactional=transactional),
        convert_text(html, is_html=True, transactional=transactional),
    )
    notes: list[str] = []
    send_notes: list[str] = []
    if any(part.unconvertible for part in parts):
        notes.append(
            f"PostHog can't convert this email, because it has more than {MAX_TAGS} Brevo tags or a tag that never "
            "closes. Rebuild it in PostHog."
        )
    if unsupported := list(dict.fromkeys(tag for part in parts for tag in part.unsupported)):
        notes.append(
            f"PostHog can't convert {_shown(unsupported)}, so it shows as text. Replace it with Liquid or remove it."
            if len(unsupported) == 1
            else f"PostHog can't convert {_shown(unsupported)}, so they show as text. Replace them with Liquid or "
            "remove them."
        )
    if hidden := list(dict.fromkeys(tag for part in parts for tag in part.hidden_conditions)):
        notes.append(
            f"PostHog can't convert {_shown(hidden)}, so it hid the section it controls. Rewrite it in Liquid to show "
            "the section again."
            if len(hidden) == 1
            else f"PostHog can't convert {_shown(hidden)}, so it hid the sections they control. Rewrite them in "
            "Liquid to show those sections again."
        )
    if any(part.has_conditions for part in parts):
        notes.append("PostHog converted the if conditions to Liquid. Send yourself a test to check each one.")
    if any(part.dropped_unsubscribe for part in parts):
        notes.append(
            "PostHog removed Brevo's unsubscribe link, because PostHog's link manages marketing email and this email "
            "is transactional. Add your own link if it needs one."
        )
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
    return ConvertedEmail(
        subject=parts[0].text,
        html=parts[1].text,
        notes=tuple(notes),
        send_notes=tuple(send_notes),
        unconvertible=any(part.unconvertible for part in parts),
    )


def _shown(items: list[str]) -> str:
    shown = ", ".join(items[:_MAX_NOTED_TAGS])
    return f"{shown} and {len(items) - _MAX_NOTED_TAGS} more" if len(items) > _MAX_NOTED_TAGS else shown


class _Converter:
    def __init__(self, text: str, *, is_html: bool, allows_raw: bool = True, transactional: bool = False) -> None:
        self.allows_raw = allows_raw
        self.transactional = transactional
        self.dropped_unsubscribe = False
        self.text = text
        self.html = HtmlContext() if is_html else None
        self._fed = 0
        self.contact_attributes: list[str] = []
        self.params: list[str] = []
        self.unsupported: list[str] = []
        self.hidden_conditions: list[str] = []
        self.has_conditions = False
        self.preferences_link = False

    def convert(self) -> ConvertedText:
        tags = _tags(self.text)
        if tags is None:
            # Printing the source instead would show what tags hide, such as comments, filter keys and sections only
            # some recipients see.
            return ConvertedText(text="", unconvertible=True)
        conditions, unclosed = self._conditions(tags)
        out: list[str] = []
        cursor = 0
        # For each open condition: where it started, where each branch ended, and whether it has an else.
        open_branches: list[tuple[Place, list[Place], list[bool]]] = []
        for tag in tags:
            self._feed(tag.start)
            condition = conditions.get(tag.start)
            if tag.block == "comment":
                liquid = ""
                self._fed = tag.end
            elif tag.block == "verbatim":
                liquid = _literal(tag.block_body)
                self._feed_printed(tag.block_body, tag.end)
            elif tag.block:
                # The block prints nothing, so the text after it continues from where it started.
                self.hidden_conditions.append(_tag_name(tag.source))
                liquid = f"{{% if false %}}{self._shown_block(tag)}{{% endif %}}"
                self._fed = tag.end
            elif condition is not None:
                self._follow_branch(condition, open_branches)
                self._fed = tag.end
                liquid = condition.liquid if condition.liquid is not None else _literal(self._as_text(tag.source))
            else:
                output = self._output(tag.output) if tag.output is not None else None
                if output is None:
                    self.unsupported.append(_tag_name(tag.source))
                    printed = self._as_text(tag.source)
                    liquid = _literal(printed)
                    self._feed_printed(printed, tag.end)
                else:
                    self._feed_printed("x", tag.end)
                    if self.html is not None and " | raw" in output:
                        # Unescaped HTML can leave a tag or attribute open, so nothing after it is known.
                        self.html.untrusted = True
                    liquid = output
            _append(out, _literal(self.text[cursor : tag.start]))
            _append(out, liquid)
            cursor = tag.end
        _append(out, _literal(self.text[cursor:]))
        _append(out, "{% endif %}" * unclosed)
        return ConvertedText(
            text="".join(out),
            contact_attributes=tuple(dict.fromkeys(self.contact_attributes)),
            params=tuple(dict.fromkeys(self.params)),
            unsupported=tuple(dict.fromkeys(self.unsupported)),
            has_conditions=self.has_conditions,
            hidden_conditions=tuple(dict.fromkeys(self.hidden_conditions)),
            preferences_link=self.preferences_link,
            dropped_unsubscribe=self.dropped_unsubscribe,
        )

    def _follow_branch(
        self, condition: _ConditionTag, open_branches: list[tuple[Place, list[Place], list[bool]]]
    ) -> None:
        """Reads each branch of a condition from where the condition started. Branches that leave the HTML in
        different places hide where later values sit, so none of them convert. A hidden block prints nothing, so the
        text after it continues from where the block started."""
        if self.html is None:
            return
        branch = condition.branch
        if branch == "if":
            open_branches.append((self.html.snapshot(), [], [False]))
            return
        start, ends, has_else = open_branches[-1]
        ends.append(self.html.snapshot())
        if branch != "endif":
            has_else[0] = has_else[0] or branch == "else"
            self.html.restore(start)
            return
        open_branches.pop()
        if condition.hidden:
            self.html.restore(start)
            return
        if not has_else[0]:
            ends.append(start)
        self.html.restore(ends[0])
        if any(end != ends[0] for end in ends):
            self.html.untrusted = True

    def _feed(self, end: int) -> None:
        if self.html is not None:
            self.html.feed(self.text[self._fed : end])
        self._fed = end

    def _feed_printed(self, printed: str, end: int) -> None:
        """Follows what a tag prints in place of its source, then continues after the tag."""
        if self.html is not None:
            self.html.feed(printed)
        self._fed = end

    def _shown_block(self, tag: _Tag) -> str:
        """The block's source with every tag in it shown as text, so a person can see what to rewrite."""
        out: list[str] = []
        cursor = tag.start
        for inner in tag.inner:
            _append(out, _literal(self.text[cursor : inner.start]))
            _append(out, _literal(self._as_text(inner.source)))
            cursor = inner.end
        _append(out, _literal(self.text[cursor : tag.end]))
        return "".join(out)

    def _as_text(self, source: str) -> str:
        # An argument can hold a secret, such as the key of an encryption filter, or markup that would become live HTML.
        shown = _without_arguments(source)
        return html.escape(shown) if self.html is not None else shown

    def _output(self, body: str) -> str | None:
        # In HTML, a value goes only where Liquid's escaping keeps it inside: page text, or a quoted attribute that
        # isn't a script, style or URL list. Anywhere else, such as an unquoted attribute, the tag shows as text.
        where = None if self.html is None else self.html.where()
        if self.html is not None and (
            self.html.untrusted
            or not (where in ("text", "title") or (where == "value" and self.html.plain_attribute()))
        ):
            return None
        head, *filters = _split_filters(body)
        head = head.strip()
        if head in (_UNSUBSCRIBE, _PREFERENCES) and not filters and self.transactional:
            # A transactional send ignores marketing preferences, so a link to them would unsubscribe no one.
            self.dropped_unsubscribe = True
            return ""
        if head == _UNSUBSCRIBE and not filters:
            return "{{ unsubscribe_url }}"
        if head == _PREFERENCES and not filters:
            self.preferences_link = True
            return "{{ unsubscribe_url }}"
        value = self._value(head)
        if value is None:
            return None
        if self.html is not None and value.contact_attribute and where == "value":
            if self.html.attribute not in _TEXT_ATTRIBUTES:
                return None
        # Anyone with the project token can set their own person properties, so their HTML never goes into an email.
        # Unescaped HTML only goes into page text, where it can't end an attribute.
        converted_filters = _filters(
            filters, allows_raw=self.allows_raw and value.contact_attribute is None and where in (None, "text")
        )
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

    def _conditions(self, tags: Iterable[_Tag]) -> tuple[dict[int, _ConditionTag], int]:
        """Each condition tag that belongs to an `{% if %}` block, by its position, and how many blocks never close.

        A block whose conditions all convert becomes the same Liquid block. Any other block becomes `{% if false %}`,
        so its sections never show, and its other tags show as text inside it. A tag outside any block shows as text
        and is named in a note."""
        converted: dict[int, _ConditionTag] = {}
        blocks: list[_Block] = []
        for tag in tags:
            if tag.statement is None or tag.block:
                continue
            parts = _statement_parts(tag.statement)
            keyword, argument = parts.keyword, parts.argument
            if keyword not in ("if", "elif", "else", "endif"):
                continue
            shown = _tag_name(tag.source)
            if keyword == "if":
                blocks.append(_Block(opening=shown))
            elif not blocks:
                continue
            block = blocks[-1]
            block.tags.append((tag.start, keyword, tag.source))
            if keyword in ("if", "elif"):
                test = None if block.has_else else self._test(argument, block.recorded)
                if test is None:
                    block.unconvertible = block.unconvertible or shown
                else:
                    block.tags[-1] = (tag.start, keyword, f"{{% {'if' if keyword == 'if' else 'elsif'} {test} %}}")
            elif keyword == "else":
                if argument or block.has_else:
                    block.unconvertible = block.unconvertible or shown
                block.has_else = True
            else:
                if argument:
                    block.unconvertible = block.unconvertible or shown
                self._close(blocks.pop(), converted)
        for block in blocks:
            block.unconvertible = block.unconvertible or block.opening
            self._close(block, converted)
        return converted, len(blocks)

    def _close(self, block: _Block, tags: dict[int, _ConditionTag]) -> None:
        if block.unconvertible is None:
            self.has_conditions = True
            for value in block.recorded:
                self._record(value)
            for position, keyword, liquid in block.tags:
                tags[position] = _ConditionTag(
                    liquid={"else": "{% else %}", "endif": "{% endif %}"}.get(keyword, liquid), branch=keyword
                )
            return
        self.hidden_conditions.append(block.unconvertible)
        for position, keyword, _ in block.tags:
            hidden = {"if": "{% if false %}", "endif": "{% endif %}"}.get(keyword)
            tags[position] = _ConditionTag(liquid=hidden, branch=keyword, hidden=True)

    def _test(self, argument: str, recorded: list[_Value]) -> str | None:
        parts = _statement_parts(argument)
        negate = parts.keyword == "not"
        if negate:
            argument = parts.argument
        comparison = _comparison(argument)
        value = self._value(comparison.path)
        if value is None or (comparison.operator and negate):
            return None
        if value.contact_attribute and self.transactional:
            # The send has no person properties, so every contact attribute reads as missing, and a test that passes on
            # a missing value would show the section to everyone.
            return None
        recorded.append(value)
        if comparison.operator is None:
            # Brevo treats an empty string or list, false and 0 as false, where Liquid treats all but false as true.
            # Liquid's `empty` matches an empty string or list. The contacts step stores an attribute as text, so a
            # person property can also hold "false" or "0" for those.
            falsy = ("false", "empty", "0", '"false"', '"0"') if value.contact_attribute else ("false", "empty", "0")
            if negate:
                return " or ".join([f"{value.liquid} == nil", *(f"{value.liquid} == {x}" for x in falsy)])
            return " and ".join([value.liquid, *(f"{value.liquid} != {x}" for x in falsy if x != "false")])
        string = _STRING.fullmatch(comparison.literal or "")
        if string is None:
            # A number compares differently once the contacts step stores it as text, so its section is hidden.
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
        # Split at the first colon rather than with one pattern, because a pattern with two optional runs of spaces
        # backtracks for a long time on a long argument.
        name, colon, argument_text = source.partition(":")
        name = name.strip()
        argument = argument_text.strip() if colon else None
        if not _FILTER_NAME.fullmatch(name) or (argument is not None and "\n" in argument):
            return None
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


def _tags(text: str) -> list[_Tag] | None:
    """Every tag in the text, with each block in `_BLOCKS` as one tag. None past MAX_TAGS, or when a `{%` never closes
    within the length cap, since the section it might guard would print for everyone."""
    tags: list[_Tag] = []
    for tag in _scan(text):
        if len(tags) >= MAX_TAGS or tag.source in ("{%", "{#") or _rebinds_a_value(tag):
            return None
        tags.append(tag)
    # Pairs each opening with its closing in one pass, so a template full of unclosed openings stays quick.
    closing_of: dict[int, int] = {}
    open_blocks: dict[str, list[int]] = {}
    for index, tag in enumerate(tags):
        keyword = tag.keyword
        if tag.block:
            continue
        if keyword in _BLOCKS:
            open_blocks.setdefault(keyword, []).append(index)
        elif keyword.startswith("end") and open_blocks.get(keyword[3:]):
            closing_of[open_blocks[keyword[3:]].pop()] = index
    blocks: list[_Tag] = []
    index = 0
    while index < len(tags):
        tag = tags[index]
        closing = closing_of.get(index)
        if closing is None:
            blocks.append(tag)
            index += 1
            continue
        end = tags[closing]
        blocks.append(
            _Tag(
                start=tag.start,
                end=end.end,
                source=tag.source,
                statement=tag.statement,
                block=tag.keyword,
                block_body=text[tag.end : end.start],
                inner=tuple(tags[index : closing + 1]),
            )
        )
        index = closing + 1
    return blocks


@frozen
class _Statement:
    keyword: str
    argument: str


def _statement_parts(statement: str) -> _Statement:
    """The keyword and the rest, split at any whitespace, since Brevo also accepts a tab or a line break there."""
    parts = statement.split(maxsplit=1)
    return _Statement(keyword=parts[0] if parts else "", argument=parts[1].strip() if len(parts) > 1 else "")


def _rebinds_a_value(tag: _Tag) -> bool:
    """A `{% set %}` that replaces `params` or `contact` changes what every later tag reads, which PostHog can't follow."""
    statement = _statement_parts(tag.statement or "")
    keyword, argument = statement.keyword, statement.argument
    target = argument.partition("=")[0].strip()
    return keyword in ("set", "assign") and target.split(".")[0] in ("params", "contact")


def _scan(text: str) -> Iterator[_Tag]:
    position = 0
    # Where each comment and verbatim block could end, found in one pass, so an opening that never closes doesn't
    # search the rest of the text again.
    block_ends: dict[str, list[re.Match[str]]] | None = None
    while (opening := _TAG_OPENING.search(text, position)) is not None:
        if opening.group(0) == "{#":
            # A comment prints nothing, and a tag inside it is part of the comment.
            comment_end = text.find("#}", opening.end(), opening.end() + _MAX_COMMENT)
            if comment_end < 0:
                yield _Tag(start=opening.start(), end=opening.end(), source="{#")
                position = opening.end()
                continue
            yield _Tag(
                start=opening.start(),
                end=comment_end + 2,
                source=text[opening.start() : comment_end + 2],
                block="comment",
            )
            position = comment_end + 2
            continue
        closer = "}}" if opening.group(0) == "{{" else "%}"
        end = _tag_end(text, opening.end(), closer)
        if end is None:
            yield _Tag(start=opening.start(), end=opening.end(), source=opening.group(0))
            position = opening.end()
            continue
        # Brevo's `{%-` and `-%}` only trim whitespace around the tag, so the tag itself reads the same without them.
        body = text[opening.end() : end - 2].removeprefix("-").removesuffix("-")
        tag = _Tag(
            start=opening.start(),
            end=end,
            source=text[opening.start() : end],
            output=body if closer == "}}" else None,
            statement=body if closer == "%}" else None,
        )
        keyword = tag.keyword
        # Nothing inside a comment or verbatim block is a tag, so it ends at the first closing tag after it.
        if keyword in ("comment", "verbatim") and block_ends is None:
            block_ends = {"comment": [], "verbatim": []}
            for found in _BLOCK_END.finditer(text):
                block_ends[found.group(1)].append(found)
        if block_ends is not None and keyword in block_ends and (closing := _first_after(block_ends[keyword], end)):
            yield _Tag(
                start=tag.start,
                end=closing.end(),
                source=tag.source,
                statement=tag.statement,
                block=keyword,
                block_body=text[end : closing.start()],
            )
            position = closing.end()
            continue
        yield tag
        position = end


def _first_after(matches: list[re.Match[str]], position: int) -> re.Match[str] | None:
    index = bisect.bisect_left(matches, position, key=lambda match: match.start())
    return matches[index] if index < len(matches) else None


def _tag_end(text: str, start: int, closer: str) -> int | None:
    """Where the tag that opens before `start` ends. A delimiter inside a quoted argument belongs to the argument."""
    quote = ""
    limit = min(len(text), start + _MAX_TAG_BODY + len(closer))
    for index in range(start, limit):
        character = text[index]
        if quote:
            if character == quote:
                quote = ""
        elif character in "\"'":
            quote = character
        elif text.startswith(closer, index):
            return index + len(closer)
        elif character == "{" and text[index + 1 : index + 2] in ("{", "%"):
            return None
    return None


# A value's path, which names an attribute or param rather than holding the template's own text.
_PLAIN_PATH = re.compile(r"[A-Za-z_][\w.-]{0,200}")


def _tag_name(source: str) -> str:
    """The tag for a note: a value's path and its filter names, or a statement's keyword. A note is kept in the run and
    the template's description, so no argument, comparison or literal from the template goes into it."""
    if source.startswith("{%") and source.endswith("%}") and len(source) >= 4:
        return f"{{% {_statement_parts(source[2:-2].removeprefix('-').removesuffix('-')).keyword} %}}"
    shown = _without_arguments(source)
    if shown.startswith("{{") and not _PLAIN_PATH.fullmatch(_split_filters(source[2:-2])[0].strip()):
        return "{{ … }}"
    return shown


def _without_arguments(source: str) -> str:
    """The tag with each filter's argument left out, for showing it in an email or a note."""
    for opening, closing in (("{{", "}}"), ("{%", "%}")):
        if source.startswith(opening) and source.endswith(closing) and len(source) >= 4:
            head, *filters = _split_filters(source[2:-2])
            names = "".join(f" | {name.partition(':')[0].strip()}" for name in filters)
            return f"{opening} {head.strip()}{names} {closing}"
    return source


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
