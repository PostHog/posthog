"""Go's text/template language for annotations, with the functions Prometheus and vmalert add.

Prometheus, vmalert and Grafana all write annotations in this language, so a rule ported from one of
them renders here as it did there. The output matches Go's for the subset below, down to how a number
prints.

The subset has `if`, `else if`, `else` and `with`, pipelines, parentheses, and the functions in
`_FUNCTIONS`. It has no `range`, no variable assignment and no `define` or `template`. So a render
visits each node of the parse tree at most once, and the tree is no larger than the annotation. Patterns
run on RE2, so one search is linear in its text, but `reReplaceAll` searches once per match. `_Budget`
stops a render that writes more than `_MAX_RENDER_CHARS`, scans more than `_MAX_SCAN_STEPS`, or takes more
than `_MAX_STEPS` steps in Python reading formats and replacements or expanding matches.
"""

import re
import enum
import math
import operator
import functools
import itertools
from collections.abc import Callable, Iterator, Mapping, Sequence
from decimal import Decimal
from typing import Final, Union

import re2

from posthog.dataclasses import frozen

_MAX_RENDER_CHARS: Final = 64 * 1024
# A search costs up to a few nanoseconds per character for each instruction in the pattern's program, once
# RE2 falls back from its DFA, so the limit counts characters times instructions.
_MAX_SCAN_STEPS: Final = 16 * 1024 * 1024
_MAX_PATTERN_PROGRAM: Final = 256
_MAX_PATTERN_GROUPS: Final = 64
_MAX_PATTERN_CHARS: Final = 1024
# Compiling costs RE2 microseconds per pattern character, such as for each Unicode class it expands, so a
# character of pattern is charged as many steps.
_COMPILE_STEPS_PER_CHAR: Final = 16
_MAX_STEPS: Final = 256 * 1024
# RE2's memory for one pattern, its lazily built DFA included. Past it RE2 falls back to a slower linear matcher.
_MAX_PATTERN_MEMORY: Final = 256 * 1024
_MAX_NESTING: Final = 32
_MAX_FORMAT_WIDTH: Final = 1024

_TRIM_SPACE: Final = " \t\r\n"
# The lexer's own patterns use `re`, which matches from an offset in place. The re2 binding re-encodes the whole
# source on every call, which makes lexing quadratic. None of these can backtrack more than linearly.
_IDENTIFIER: Final = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_FIELD_CHAIN: Final = re.compile(r"(?:\.[a-zA-Z_][a-zA-Z0-9_]*)+")
_NUMBER: Final = re.compile(r"[+-]?(?:0[xX][0-9a-fA-F]+|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)")
_UNSUPPORTED_KEYWORDS: Final = frozenset({"range", "define", "template", "block", "break", "continue"})
_VARIABLES: Final = frozenset({"$", "$labels", "$value"})


class TemplateError(ValueError):
    """A template that does not parse, or that fails while it renders. The message is for the alert's author."""


@frozen
class LabelsData:
    """The value of `.` and `$`, which Prometheus fills with the alert's fields."""

    labels: Mapping[str, str]
    value: float | None


@frozen
class _NoValue:
    """`$value` for a check that measured nothing, such as one that failed. Prometheus always has a value.

    It prints as nothing, alone, through `printf` and through the humanize functions, and compares as NaN does,
    so a summary stays readable on a failure message instead of being left out.
    """


_NO_VALUE: Final = _NoValue()

Value = Union[str, int, float, bool, None, Mapping[str, str], LabelsData, _NoValue]


# Parse tree. Each node is immutable, so a parsed template can be cached and shared.


@frozen
class _String:
    value: str


@frozen
class _Number:
    value: int | float


@frozen
class _Constant:
    value: bool | None


@frozen
class _Variable:
    name: str
    fields: tuple[str, ...]


@frozen
class _Dot:
    fields: tuple[str, ...]


@frozen
class _Function:
    name: str


@frozen
class _Parenthesized:
    pipeline: "_Pipeline"


_Operand = Union[_String, _Number, _Constant, _Variable, _Dot, _Function, _Parenthesized]


@frozen
class _Command:
    operands: tuple[_Operand, ...]


@frozen
class _Pipeline:
    commands: tuple[_Command, ...]


@frozen
class Text:
    text: str


@frozen
class Action:
    pipeline: _Pipeline


@frozen
class Conditional:
    """`if` with its `else if` branches, or `with`, which also sets `.` inside its body."""

    sets_dot: bool
    branches: tuple[tuple[_Pipeline, tuple["Node", ...]], ...]
    otherwise: tuple["Node", ...]


Node = Union[Text, Action, Conditional]


@frozen
class Template:
    nodes: tuple[Node, ...]

    def label_references(self) -> list[str]:
        """The label names the template reads, such as `$labels.<name>`, or `.<name>` inside `{{ with $labels }}`.

        Raises for a field of `.` or `$` that the alert data does not have, such as `.Foo` outside a `with`, for a
        field of `.` where `.` could hold anything, and for printing the alert data whole.
        """
        return list(_label_references(self.nodes, _DotKind.ROOT))

    def literal_patterns(self) -> list[str]:
        """The patterns the template passes to `reReplaceAll` or `match` as literals, to check when it is saved."""
        return [
            pattern.value
            for command in _commands(self.nodes)
            if isinstance(function := command.operands[0], _Function)
            and function.name in ("reReplaceAll", "match")
            and len(command.operands) > 1
            and isinstance(pattern := command.operands[1], _String)
        ]


def reads_data(nodes: Sequence[Node]) -> bool:
    """Whether the nodes read a label, the value or `.`, so that what they render depends on the check."""
    return any(isinstance(operand, _Variable | _Dot) for operand in _operands(nodes))


class _DotKind(enum.Enum):
    """What `.` holds where an operand sits: the alert data, its labels, or anything else a `with` set."""

    ROOT = "root"
    LABELS = "labels"
    OTHER = "other"


def _label_references(nodes: Sequence[Node], dot: _DotKind) -> Iterator[str]:
    for node in nodes:
        if isinstance(node, Action):
            if _pipeline_kind(node.pipeline, dot) == _DotKind.ROOT:
                raise TemplateError("`.` cannot be printed whole. Use `.Labels` or `.Value`.")
            yield from _pipeline_label_references(node.pipeline, dot)
        elif isinstance(node, Conditional):
            for pipeline, body in node.branches:
                yield from _pipeline_label_references(pipeline, dot)
                yield from _label_references(body, _pipeline_kind(pipeline, dot) if node.sets_dot else dot)
            yield from _label_references(node.otherwise, dot)


def _pipeline_label_references(pipeline: _Pipeline, dot: _DotKind) -> Iterator[str]:
    for command in _pipeline_commands(pipeline):
        for operand in command.operands:
            if (name := _label_reference(operand, dot)) is not None:
                yield name


def _label_reference(operand: _Operand, dot: _DotKind) -> str | None:
    if isinstance(operand, _Variable) and operand.name == "$labels":
        return operand.fields[0] if operand.fields else None
    if isinstance(operand, _Variable) and operand.name == "$":
        return _root_label_reference(operand.fields)
    if not isinstance(operand, _Dot):
        return None
    if dot == _DotKind.ROOT:
        return _root_label_reference(operand.fields)
    if dot == _DotKind.LABELS:
        return operand.fields[0] if operand.fields else None
    if operand.fields:
        # `.` here came from a `with` whose value is not known until render, and could be the labels.
        raise TemplateError(f"`.{operand.fields[0]}` cannot be checked here. Use `$labels.<name>` to read a label.")
    return None


def _root_label_reference(fields: tuple[str, ...]) -> str | None:
    if fields and fields[0] not in ("Labels", "Value"):
        raise TemplateError(f"`.{fields[0]}` is not available. Use `.Labels` or `.Value`.")
    return fields[1] if fields[:1] == ("Labels",) and len(fields) > 1 else None


def _pipeline_kind(pipeline: _Pipeline, dot: _DotKind) -> _DotKind:
    """What a pipeline evaluates to, when it is a lone `$`, `$labels` or `.`, a field of one, or one in parentheses."""
    if len(pipeline.commands) != 1 or len(pipeline.commands[0].operands) != 1:
        return _DotKind.OTHER
    operand = pipeline.commands[0].operands[0]
    if isinstance(operand, _Parenthesized):
        return _pipeline_kind(operand.pipeline, dot)
    if isinstance(operand, _Variable):
        kind = {"$": _DotKind.ROOT, "$labels": _DotKind.LABELS}.get(operand.name, _DotKind.OTHER)
    elif isinstance(operand, _Dot):
        kind = dot
    else:
        return _DotKind.OTHER
    if not operand.fields:
        return kind
    return _DotKind.LABELS if kind == _DotKind.ROOT and operand.fields == ("Labels",) else _DotKind.OTHER


def _operands(nodes: Sequence[Node]) -> Iterator[_Operand]:
    return (operand for command in _commands(nodes) for operand in command.operands)


def _commands(nodes: Sequence[Node]) -> Iterator[_Command]:
    for node in nodes:
        if isinstance(node, Action):
            yield from _pipeline_commands(node.pipeline)
        elif isinstance(node, Conditional):
            for pipeline, body in node.branches:
                yield from _pipeline_commands(pipeline)
                yield from _commands(body)
            yield from _commands(node.otherwise)


def _pipeline_commands(pipeline: _Pipeline) -> Iterator[_Command]:
    for command in pipeline.commands:
        yield command
        for operand in command.operands:
            if isinstance(operand, _Parenthesized):
                yield from _pipeline_commands(operand.pipeline)


# Lexing and parsing.


@frozen
class _Token:
    kind: str  # "string", "number", "variable", "dot", "identifier", "(", ")", "|"
    text: str
    value: object = None


@frozen
class _Item:
    """One piece of the template source: text between actions, or the tokens of one action."""

    text: str | None
    tokens: tuple[_Token, ...]


def parse(source: str) -> Template:
    items = _lex(source)
    parsed = _parse_nodes(items, 0, depth=0)
    nodes, position, ended_by = parsed.nodes, parsed.position, parsed.ended_by
    if ended_by is not None:
        raise TemplateError(f"`{{{{ {ended_by} }}}}` has no `{{{{ if }}}}` or `{{{{ with }}}}` to close.")
    assert position == len(items)
    return Template(nodes=tuple(nodes))


@frozen
class _LexedAction:
    tokens: list[_Token]
    end: int
    trims_after: bool


@frozen
class _ParsedNodes:
    nodes: list["Node"]
    position: int
    ended_by: str | None


def _lex(source: str) -> list[_Item]:
    items: list[_Item] = []
    position = 0
    trim_next = False
    while True:
        start = source.find("{{", position)
        text = source[position:] if start == -1 else source[position:start]
        if trim_next:
            text = text.lstrip(_TRIM_SPACE)
        if start == -1:
            if text:
                items.append(_Item(text=text, tokens=()))
            return items
        inner = start + 2
        # As in Go, a trim marker is a hyphen with a space after it, so `{{-3}}` is the number -3.
        if source[inner : inner + 1] == "-" and source[inner + 1 : inner + 2] in tuple(_TRIM_SPACE):
            text = text.rstrip(_TRIM_SPACE)
            inner += 2
        if text:
            items.append(_Item(text=text, tokens=()))
        action = _lex_action(source, inner)
        tokens, position, trim_next = action.tokens, action.end, action.trims_after
        if tokens:
            items.append(_Item(text=None, tokens=tuple(tokens)))


def _lex_action(source: str, position: int) -> _LexedAction:
    """The tokens of one action, the position after its `}}`, and whether it trims the text after it."""
    comment_start = position
    while comment_start < len(source) and source[comment_start] in _TRIM_SPACE:
        comment_start += 1
    if source.startswith("/*", comment_start):
        comment_end = source.find("*/", comment_start + 2)
        if comment_end == -1:
            raise TemplateError("A `{{/*` comment has no closing `*/}}`.")
        position = comment_end + 2
        if source.startswith(" -}}", position):
            return _LexedAction(tokens=[], end=position + 4, trims_after=True)
        if source.startswith("}}", position):
            return _LexedAction(tokens=[], end=position + 2, trims_after=False)
        raise TemplateError("A comment must end with `*/}}`.")

    tokens: list[_Token] = []
    while True:
        if position >= len(source):
            raise TemplateError("A `{{` has no closing `}}`.")
        char = source[position]
        trims = char in _TRIM_SPACE and source.startswith("-}}", position + 1)
        if trims or source.startswith("}}", position):
            if not tokens:
                raise TemplateError("A `{{ }}` is empty.")
            return _LexedAction(tokens=tokens, end=position + (4 if trims else 2), trims_after=trims)
        if char in _TRIM_SPACE:
            position += 1
            continue
        if char in "()|":
            tokens.append(_Token(kind=char, text=char))
            position += 1
        elif char == '"':
            value, position = _lex_quoted(source, position)
            tokens.append(_Token(kind="string", text=value, value=value))
        elif char == "`":
            end = source.find("`", position + 1)
            if end == -1:
                raise TemplateError("A raw string has no closing backquote.")
            value = source[position + 1 : end]
            tokens.append(_Token(kind="string", text=value, value=value))
            position = end + 1
        elif char == "$":
            name_match = _IDENTIFIER.match(source, position + 1)
            name = "$" + (name_match.group(0) if name_match else "")
            position += len(name)
            fields_match = _FIELD_CHAIN.match(source, position)
            fields = fields_match.group(0) if fields_match else ""
            position += len(fields)
            if source.startswith((":=", "="), _skip_space(source, position)):
                raise TemplateError("Templates cannot assign variables.")
            tokens.append(_Token(kind="variable", text=name + fields, value=(name, _split_fields(fields))))
        elif (number := _NUMBER.match(source, position)) and (
            char != "." or source[position + 1 : position + 2].isdigit()
        ):
            tokens.append(_Token(kind="number", text=number.group(0), value=_number(number.group(0))))
            position = number.end()
        elif char == ".":
            fields_match = _FIELD_CHAIN.match(source, position)
            fields = fields_match.group(0) if fields_match else ""
            position += max(len(fields), 1)
            tokens.append(_Token(kind="dot", text="." + fields.lstrip("."), value=_split_fields(fields)))
        elif identifier := _IDENTIFIER.match(source, position):
            tokens.append(_Token(kind="identifier", text=identifier.group(0)))
            position = identifier.end()
        else:
            raise TemplateError(f"A template has an unexpected `{char}`.")


def _skip_space(source: str, position: int) -> int:
    while position < len(source) and source[position] in " \t":
        position += 1
    return position


def _split_fields(chain: str) -> tuple[str, ...]:
    return tuple(field for field in chain.split(".") if field)


def _number(text: str) -> int | float:
    # Go reads a constant with a point or an exponent as a float64 and any other as an int, and refuses
    # one that does not fit. A larger one would also overflow `float()` and `str()` when it renders.
    unsigned = text.lstrip("+-")
    if len(unsigned) > 64:
        raise TemplateError(f"The number `{text}` is too large.")
    number: int | float
    if unsigned[:2].lower() == "0x":
        number = int(text, 16)
    elif any(char in unsigned for char in ".eE"):
        number = float(text)
    elif unsigned.startswith("0") and len(unsigned) > 1:
        # A leading zero makes the rest octal, as in Go.
        try:
            number = int(text, 8)
        except ValueError:
            raise TemplateError(f"`{text}` is not a valid octal number.") from None
    else:
        number = int(text)
    if isinstance(number, float) and math.isinf(number) or isinstance(number, int) and not -(2**63) <= number < 2**64:
        raise TemplateError(f"The number `{text}` is too large.")
    return number


_ESCAPES: Final = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", '"': '"'}


def _lex_quoted(source: str, position: int) -> tuple[str, int]:
    chars: list[str] = []
    position += 1
    while True:
        if position >= len(source) or source[position] == "\n":
            raise TemplateError("A quoted string has no closing quote.")
        char = source[position]
        if char == '"':
            return "".join(chars), position + 1
        if char != "\\":
            chars.append(char)
            position += 1
            continue
        escape = source[position + 1 : position + 2]
        if escape in _ESCAPES:
            chars.append(_ESCAPES[escape])
            position += 2
        elif escape in ("x", "u", "U"):
            digits = {"x": 2, "u": 4, "U": 8}[escape]
            hex_digits = source[position + 2 : position + 2 + digits]
            if len(hex_digits) != digits or not all(digit in "0123456789abcdefABCDEF" for digit in hex_digits):
                raise TemplateError(f"A quoted string has a bad `\\{escape}` escape.")
            code = int(hex_digits, 16)
            if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                raise TemplateError(f"A quoted string has a bad `\\{escape}` escape.")
            chars.append(chr(code))
            position += 2 + digits
        else:
            raise TemplateError("A quoted string has an unknown escape.")


def _parse_nodes(items: list[_Item], position: int, depth: int) -> _ParsedNodes:
    """Nodes up to an `else` or `end`, which it names in `ended_by` without consuming it."""
    if depth > _MAX_NESTING:
        raise TemplateError("A template nests too deeply.")
    nodes: list[Node] = []
    while position < len(items):
        item = items[position]
        if item.text is not None:
            nodes.append(Text(text=item.text))
            position += 1
            continue
        first = item.tokens[0]
        keyword = first.text if first.kind == "identifier" else None
        if keyword in ("else", "end"):
            return _ParsedNodes(nodes=nodes, position=position, ended_by=keyword)
        if keyword in _UNSUPPORTED_KEYWORDS:
            raise TemplateError(f"Templates do not support `{keyword}`.")
        if keyword in ("if", "with"):
            node, position = _parse_conditional(items, position, depth)
            nodes.append(node)
            continue
        nodes.append(Action(pipeline=_parse_pipeline(list(item.tokens), depth)))
        position += 1
    return _ParsedNodes(nodes=nodes, position=position, ended_by=None)


def _parse_conditional(items: list[_Item], position: int, depth: int) -> tuple[Conditional, int]:
    keyword = items[position].tokens[0].text
    branches: list[tuple[_Pipeline, tuple[Node, ...]]] = []
    otherwise: tuple[Node, ...] = ()
    condition = list(items[position].tokens[1:])
    position += 1
    while True:
        pipeline = _parse_pipeline(condition, depth, context=keyword)
        parsed = _parse_nodes(items, position, depth + 1)
        body, position, ended_by = parsed.nodes, parsed.position, parsed.ended_by
        branches.append((pipeline, tuple(body)))
        if ended_by is None:
            raise TemplateError(f"A `{{{{ {keyword} }}}}` has no `{{{{ end }}}}`.")
        tokens = items[position].tokens
        position += 1
        if ended_by == "end":
            _expect_bare(tokens, "end")
            break
        if len(tokens) > 1:
            if keyword != "if" or tokens[1].kind != "identifier" or tokens[1].text != "if":
                raise TemplateError("Only `{{ else if }}` can follow `{{ else` in a template.")
            condition = list(tokens[2:])
            continue
        parsed = _parse_nodes(items, position, depth + 1)
        body, position, ended_by = parsed.nodes, parsed.position, parsed.ended_by
        otherwise = tuple(body)
        if ended_by != "end":
            raise TemplateError(f"A `{{{{ {keyword} }}}}` has no `{{{{ end }}}}`.")
        _expect_bare(items[position].tokens, "end")
        position += 1
        break
    return Conditional(sets_dot=keyword == "with", branches=tuple(branches), otherwise=otherwise), position


def _expect_bare(tokens: Sequence[_Token], keyword: str) -> None:
    if len(tokens) > 1:
        raise TemplateError(f"`{{{{ {keyword} }}}}` takes nothing after it.")


def _parse_pipeline(tokens: list[_Token], depth: int, context: str | None = None) -> _Pipeline:
    return _parse_span(tokens, 0, len(tokens), depth, _paired_parentheses(tokens), context)


def _paired_parentheses(tokens: Sequence[_Token]) -> dict[int, int]:
    # One pass, so a deeply nested group does not rescan its inner tokens once for each level around it.
    closing: dict[int, int] = {}
    opened: list[int] = []
    for position, token in enumerate(tokens):
        if token.kind == "(":
            opened.append(position)
        elif token.kind == ")":
            if not opened:
                raise TemplateError("A template has an unmatched `)`.")
            closing[opened.pop()] = position
    if opened:
        raise TemplateError("A template has an unclosed `(`.")
    return closing


def _parse_span(
    tokens: list[_Token], start: int, end: int, depth: int, closing: Mapping[int, int], context: str | None = None
) -> _Pipeline:
    if depth > _MAX_NESTING:
        raise TemplateError("A template nests too deeply.")
    if start == end:
        raise TemplateError(f"`{{{{ {context} }}}}` needs a condition." if context else "A template is empty.")
    commands: list[_Command] = []
    operands: list[_Operand] = []
    position = start
    while position < end:
        token = tokens[position]
        if token.kind == "|":
            if not operands:
                raise TemplateError("A pipe `|` has nothing before it.")
            commands.append(_command(operands, stage=len(commands)))
            operands = []
            position += 1
            continue
        if token.kind == "(":
            group_end = closing[position]
            operands.append(_Parenthesized(pipeline=_parse_span(tokens, position + 1, group_end, depth + 1, closing)))
            position = group_end + 1
            continue
        operands.append(_operand(token))
        position += 1
    if not operands:
        raise TemplateError("A pipe `|` has nothing after it.")
    commands.append(_command(operands, stage=len(commands)))
    return _Pipeline(commands=tuple(commands))


def _operand(token: _Token) -> _Operand:
    if token.kind == "string":
        assert isinstance(token.value, str)
        return _String(value=token.value)
    if token.kind == "number":
        assert isinstance(token.value, int | float)
        return _Number(value=token.value)
    if token.kind == "dot":
        assert isinstance(token.value, tuple)
        return _Dot(fields=token.value)
    if token.kind == "variable":
        assert isinstance(token.value, tuple)
        name, fields = token.value
        if name not in _VARIABLES:
            hint = " Write the value in the template instead." if name == "$externalLabels" else ""
            raise TemplateError(f"`{name}` is not available. Use `$labels` or `$value`.{hint}")
        return _Variable(name=name, fields=fields)
    keyword_constants: dict[str, bool | None] = {"true": True, "false": False, "nil": None}
    if token.text in keyword_constants:
        return _Constant(value=keyword_constants[token.text])
    if token.text in ("if", "else", "end", "with") or token.text in _UNSUPPORTED_KEYWORDS:
        raise TemplateError(f"`{token.text}` must start its own `{{{{ }}}}`.")
    if token.text not in _FUNCTIONS and token.text not in _SHORT_CIRCUIT:
        raise TemplateError(f"`{token.text}` is not a function templates support.")
    return _Function(name=token.text)


def _command(operands: list[_Operand], stage: int) -> _Command:
    if len(operands) > 1 and not isinstance(operands[0], _Function):
        raise TemplateError("Only a function can take arguments in a template.")
    if stage > 0 and not isinstance(operands[0], _Function):
        raise TemplateError("Only a function can follow a pipe `|`.")
    if isinstance(operands[0], _Constant) and operands[0].value is None and len(operands) == 1:
        raise TemplateError("`nil` is not a command.")
    return _Command(operands=tuple(operands))


# Rendering.


class RenderWork:
    """The searching and Python steps that several renders share, such as every annotation of one alert."""

    def __init__(self) -> None:
        self.scan_remaining = _MAX_SCAN_STEPS
        self.steps_remaining = _MAX_STEPS

    def scan(self, length: int, regex: re2._Regexp) -> None:
        if length < 0:
            raise TemplateError("A template's pattern matched past the end of its text.")
        # A search can read to the end of its text before it settles on a match, so each one is charged that much.
        # A capturing search can also copy every group at each step.
        self.scan_remaining -= length * regex.programsize * (regex.groups + 1)
        if self.scan_remaining < 0:
            raise TemplateError("A template's patterns search too much text.")

    def step(self, count: int) -> None:
        # Work done in Python, such as reading a printf format a character at a time, is far slower than RE2
        # scanning a character, so it gets its own limit. Output it writes may be much smaller than the work.
        self.steps_remaining -= count
        if self.steps_remaining < 0:
            raise TemplateError("A template does too much work to render.")


class _Budget:
    """One render's output allowance, and the work it shares with the other renders of the same alert."""

    def __init__(self, work: RenderWork) -> None:
        self.remaining = _MAX_RENDER_CHARS
        self.work = work

    def spend(self, text: str) -> str:
        self.remaining -= len(text)
        if self.remaining < 0:
            raise TemplateError("A template renders too much text.")
        return text

    def scan(self, length: int, regex: re2._Regexp) -> None:
        self.work.scan(length, regex)

    def step(self, count: int) -> None:
        self.work.step(count)


def render(
    nodes: Sequence[Node],
    *,
    data: LabelsData,
    escape_output: Callable[[str], str] | None = None,
    work: RenderWork | None = None,
) -> str:
    """The template's text. `escape_output` applies to what each action prints, not to the template's own text.

    Renders given the same `work` share one limit on searching and steps, each with its own output limit.
    """
    budget = _Budget(RenderWork() if work is None else work)
    parts: list[str] = []
    _render_nodes(nodes, data, data, escape_output, budget, parts)
    return "".join(parts)


def _render_nodes(
    nodes: Sequence[Node],
    dot: Value,
    data: LabelsData,
    escape_output: Callable[[str], str] | None,
    budget: _Budget,
    parts: list[str],
) -> None:
    for node in nodes:
        if isinstance(node, Text):
            parts.append(budget.spend(node.text))
        elif isinstance(node, Action):
            printed = _print_action(_evaluate_pipeline(node.pipeline, dot, data, budget))
            parts.append(budget.spend(escape_output(printed) if escape_output else printed))
        else:
            for pipeline, body in node.branches:
                result = _evaluate_pipeline(pipeline, dot, data, budget)
                if _truth(result):
                    _render_nodes(body, result if node.sets_dot else dot, data, escape_output, budget, parts)
                    break
            else:
                _render_nodes(node.otherwise, dot, data, escape_output, budget, parts)


def _print_action(value: Value) -> str:
    # A check with no value has no Go equivalent, and printing nothing keeps the text around it readable.
    if value is None:
        return ""
    return _sprint_one(value)


def _evaluate_pipeline(pipeline: _Pipeline, dot: Value, data: LabelsData, budget: _Budget) -> Value:
    result: Value = None
    for stage, command in enumerate(pipeline.commands):
        piped = (result,) if stage > 0 else ()
        result = _evaluate_command(command, dot, data, budget, piped)
    return result


def _evaluate_command(
    command: _Command, dot: Value, data: LabelsData, budget: _Budget, piped: tuple[Value, ...]
) -> Value:
    first = command.operands[0]
    if not isinstance(first, _Function):
        return _evaluate_operand(first, dot, data, budget)
    if first.name in _SHORT_CIRCUIT:
        return _short_circuit(first.name, command.operands[1:], piped, dot, data, budget)
    function = _FUNCTIONS[first.name]
    arguments = [_evaluate_operand(operand, dot, data, budget) for operand in command.operands[1:]]
    arguments.extend(piped)
    return function(arguments, budget)


def _short_circuit(
    name: str, operands: Sequence[_Operand], piped: tuple[Value, ...], dot: Value, data: LabelsData, budget: _Budget
) -> Value:
    # Go's `and` and `or` stop at the first argument that decides the result, as they do in Go 1.18 and later.
    if not operands and not piped:
        raise TemplateError(f"`{name}` needs at least one argument.")
    values = itertools.chain((_evaluate_operand(operand, dot, data, budget) for operand in operands), piped)
    value: Value = None
    for value in values:
        if _truth(value) == (name == "or"):
            return value
    return value


def _evaluate_operand(operand: _Operand, dot: Value, data: LabelsData, budget: _Budget) -> Value:
    if isinstance(operand, _String | _Number | _Constant):
        return operand.value
    if isinstance(operand, _Parenthesized):
        return _evaluate_pipeline(operand.pipeline, dot, data, budget)
    if isinstance(operand, _Dot):
        return _fields(dot, operand.fields)
    if isinstance(operand, _Variable):
        if operand.name == "$labels":
            return _fields(data.labels, operand.fields)
        if operand.name == "$value":
            return _fields(_NO_VALUE if data.value is None else data.value, operand.fields)
        return _fields(data, operand.fields)
    raise TemplateError(f"`{operand.name}` needs arguments, or a pipe `|` before it.")


def _fields(value: Value, fields: Sequence[str]) -> Value:
    for field in fields:
        if isinstance(value, LabelsData):
            if field == "Labels":
                value = value.labels
            elif field == "Value":
                value = _NO_VALUE if value.value is None else value.value
            else:
                raise TemplateError(f"`.{field}` is not available. Use `.Labels` or `.Value`.")
        elif isinstance(value, Mapping):
            # A label the group does not carry reads as empty, as with Prometheus's missingkey=zero.
            value = value.get(field, "")
        else:
            raise TemplateError(f"`.{field}` cannot be read from a {_go_type(value)}.")
    return value


def _truth(value: Value) -> bool:
    if isinstance(value, _NoValue):
        return False
    if isinstance(value, LabelsData):
        return True
    if isinstance(value, Mapping):
        return len(value) > 0
    return bool(value)


# Values as Go's fmt prints them.


def _go_type(value: Value) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float64"
    if isinstance(value, str):
        return "string"
    if isinstance(value, Mapping):
        return "map[string]string"
    if isinstance(value, LabelsData):
        return "struct"
    return "<nil>"


def _sprint_one(value: Value) -> str:
    if isinstance(value, _NoValue):
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format_float(value, "g", None)
    if isinstance(value, Mapping):
        return "map[" + " ".join(f"{key}:{value[key]}" for key in sorted(value)) + "]"
    if isinstance(value, LabelsData):
        raise TemplateError("`.` cannot be printed whole. Use `.Labels` or `.Value`.")
    return "<nil>"


def _sprint(values: Sequence[Value], budget: _Budget) -> str:
    # fmt.Sprint puts a space between two operands only when neither is a string.
    parts: list[str] = []
    for index, value in enumerate(values):
        if index > 0 and not isinstance(value, str) and not isinstance(values[index - 1], str):
            parts.append(budget.spend(" "))
        parts.append(budget.spend(_sprint_one(value)))
    return "".join(parts)


def format_float(value: float, verb: str, precision: int | None) -> str:
    """`value` as Go's strconv.FormatFloat writes it for `verb` e, f or g. A precision of None means the shortest exact form."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if verb == "f":
        if precision is not None:
            return f"{value:.{precision}f}"
        return _shortest_digits(value, fixed=True)
    if verb == "e":
        if precision is not None:
            return f"{value:.{precision}e}"
        return _shortest_digits(value, exponent=True)
    if precision is not None:
        return f"{value:.{max(precision, 1)}g}"
    return _shortest_digits(value)


def _shortest_digits(value: float, *, fixed: bool = False, exponent: bool = False) -> str:
    sign, digit_tuple, decimal_exponent = Decimal(repr(value)).normalize().as_tuple()
    assert isinstance(decimal_exponent, int)
    digits = "".join(str(digit) for digit in digit_tuple).lstrip("0") or "0"
    if digits == "0":
        decimal_exponent = 0
    # Go's shortest %g uses exponent form when the exponent is below -4 or at least 6.
    point_exponent = len(digits) - 1 + decimal_exponent
    prefix = "-" if sign else ""
    if exponent or (not fixed and (point_exponent < -4 or point_exponent >= 6)):
        mantissa = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
        return f"{prefix}{mantissa}e{'-' if point_exponent < 0 else '+'}{abs(point_exponent):02d}"
    if decimal_exponent >= 0:
        return prefix + digits + "0" * decimal_exponent
    point = len(digits) + decimal_exponent
    if point <= 0:
        return prefix + "0." + "0" * -point + digits
    return prefix + digits[:point] + "." + digits[point:]


_FLAGS: Final = "-+# 0"


@frozen
class _ArgumentIndex:
    """A `[n]` in a format: the argument it selects, whether it was valid, and the position after it."""

    index: int | None
    good: bool
    end: int


def _argument_index(template: str, position: int, count: int, budget: _Budget) -> _ArgumentIndex | None:
    if template[position : position + 1] != "[":
        return None
    close = template.find("]", position + 1)
    # Go reads to the next `]` too, so a format of many unclosed `[` would otherwise reread its whole rest each time.
    budget.step((len(template) if close == -1 else close) - position)
    if close == -1 or len(template) - position < 3:
        return _ArgumentIndex(index=None, good=False, end=position + 1)
    digits = template[position + 1 : close]
    index = _decimal(digits) - 1 if digits.isascii() and digits.isdigit() else None
    good = index is not None and 0 <= index < count
    return _ArgumentIndex(index=index if good else None, good=good, end=close + 1)


def _decimal(digits: str) -> int:
    # Python refuses to convert more than a few thousand digits. Anything past nine is over every limit here anyway.
    return int(digits) if len(digits) <= 9 else 10**9


def _digits(template: str, position: int) -> int:
    while position < len(template) and template[position].isascii() and template[position].isdigit():
        position += 1
    return position


def sprintf(template: str, arguments: Sequence[Value], budget: _Budget) -> str:
    """Go's fmt.Sprintf for the verbs b, c, d, e, f, g, o, q, s, t, v and x, with `[n]` argument indexes and Go's `%!` markers for misuse."""
    budget.step(len(template))
    parts: list[str] = []
    position = 0
    argument_number = 0
    reordered = False
    while (start := template.find("%", position)) != -1:
        parts.append(budget.spend(template[position:start]))
        position = start + 1
        flags_end = position
        while flags_end < len(template) and template[flags_end] in _FLAGS:
            flags_end += 1
        flags = template[position:flags_end]
        position = flags_end
        good_index = True

        index_before_width = _argument_index(template, position, len(arguments), budget)
        if index_before_width is not None:
            reordered = True
            good_index = index_before_width.good
            if index_before_width.index is not None:
                argument_number = index_before_width.index
            position = index_before_width.end

        width_end = _digits(template, position)
        width = _decimal(template[position:width_end]) if width_end > position else None
        position = width_end
        precision = None
        if template[position : position + 1] == ".":
            precision_end = _digits(template, position + 1)
            precision = _decimal(template[position + 1 : precision_end] or "0")
            position = precision_end
        if index_before_width is not None and (width is not None or precision is not None):
            good_index = False

        if index_before_width is None:
            index_before_verb = _argument_index(template, position, len(arguments), budget)
            if index_before_verb is not None:
                reordered = True
                good_index = index_before_verb.good
                if index_before_verb.index is not None:
                    argument_number = index_before_verb.index
                position = index_before_verb.end

        if position >= len(template):
            parts.append(budget.spend("%!(NOVERB)"))
            break
        # Go reads whatever character comes next as the verb, known or not, and carries on after it.
        verb = template[position]
        position += 1
        if verb == "%":
            parts.append(budget.spend("%"))
            continue
        if (width or 0) > _MAX_FORMAT_WIDTH or (precision or 0) > _MAX_FORMAT_WIDTH:
            raise TemplateError(f"`printf` allows a width or precision of at most {_MAX_FORMAT_WIDTH}.")
        if not good_index:
            parts.append(budget.spend(f"%!{verb}(BADINDEX)"))
            continue
        if argument_number >= len(arguments):
            parts.append(budget.spend(f"%!{verb}(MISSING)"))
            continue
        argument = arguments[argument_number]
        argument_number += 1
        if verb == "q" and isinstance(argument, str):
            # Quoting walks the text a character at a time in Python.
            budget.step(len(argument))
        parts.append(budget.spend(_format_one(argument, verb, flags, width, precision)))
    else:
        parts.append(budget.spend(template[position:]))
    if not reordered and argument_number < len(arguments):
        parts.append(budget.spend("%!(EXTRA "))
        for index, value in enumerate(arguments[argument_number:]):
            parts.append(budget.spend(f"{', ' if index else ''}{_go_type(value)}={_sprint_one(value)}"))
        parts.append(budget.spend(")"))
    return "".join(parts)


def _format_one(value: Value, verb: str, flags: str, width: int | None, precision: int | None) -> str:
    if "#" in flags:
        raise TemplateError("`printf` does not support the `#` flag.")
    if isinstance(value, _NoValue):
        return ""
    text: str | None = None
    numeric = False
    if value is None:
        text = "<nil>" if verb == "v" else f"%!{verb}(<nil>)"
    elif isinstance(value, bool):
        text = ("true" if value else "false") if verb in "tv" else None
    elif isinstance(value, int):
        numeric = True
        text = _format_int(value, verb, flags, precision)
    elif isinstance(value, float):
        numeric = True
        text = _format_float_verb(value, verb, flags, precision)
    elif isinstance(value, str):
        if verb in "sv":
            text = value if precision is None else value[:precision]
        elif verb == "q":
            text = _go_quote(value)
        elif verb in "xX":
            text = value.encode().hex()
            text = text.upper() if verb == "X" else text
    elif isinstance(value, Mapping) and verb in "sv":
        text = _sprint_one(value)
    elif isinstance(value, LabelsData):
        raise TemplateError("`.` cannot be printed whole. Use `.Labels` or `.Value`.")
    if text is None:
        return f"%!{verb}({_go_type(value)}={_sprint_one(value)})"
    if isinstance(value, int) and not isinstance(value, bool) and verb in "bdoxXv" and precision is not None:
        # Go pads an integer with spaces when it has a precision, which already sets its leading zeros.
        flags = flags.replace("0", "")
    return _pad(text, flags, width, numeric)


def _format_int(value: int, verb: str, flags: str, precision: int | None) -> str | None:
    if verb == "c":
        if not 0 <= value <= 0x10FFFF or 0xD800 <= value <= 0xDFFF:
            return "\ufffd"
        return chr(value)
    bases = {"d": "d", "v": "d", "x": "x", "X": "X", "o": "o", "b": "b"}
    if verb not in bases:
        return None
    digits = format(abs(value), bases[verb])
    if precision is not None:
        digits = digits.zfill(precision) if precision or value else ""
    return _sign(value < 0, flags) + digits


def _format_float_verb(value: float, verb: str, flags: str, precision: int | None) -> str | None:
    lower = verb.lower()
    if lower not in ("e", "f", "g", "v"):
        return None
    if lower in ("e", "f") and precision is None:
        precision = 6
    text = format_float(abs(value) if not math.isnan(value) else value, "g" if lower == "v" else lower, precision)
    if text == "NaN":
        return text
    if text == "+Inf":
        return _sign(value < 0, flags) + "Inf"
    text = _sign(math.copysign(1, value) < 0, flags) + text
    return text.upper() if verb in "EG" else text


def _sign(negative: bool, flags: str) -> str:
    if negative:
        return "-"
    if "+" in flags:
        return "+"
    if " " in flags:
        return " "
    return ""


def _pad(text: str, flags: str, width: int | None, numeric: bool) -> str:
    if width is None or len(text) >= width:
        return text
    fill = width - len(text)
    if "-" in flags:
        return text + " " * fill
    if "0" in flags:
        if numeric and text[:1] in "+- " and text[1:2].isdigit():
            return text[0] + "0" * fill + text[1:]
        if numeric and not text[:1].isdigit():
            return " " * fill + text
        return "0" * fill + text
    return " " * fill + text


def _go_quote(value: str) -> str:
    escapes = {"\a": "\\a", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\v": "\\v"}
    quoted: list[str] = []
    for char in value:
        if char in ('"', "\\"):
            quoted.append("\\" + char)
        elif char in escapes:
            quoted.append(escapes[char])
        elif char.isprintable():
            quoted.append(char)
        elif ord(char) < 0x10000:
            quoted.append(f"\\x{ord(char):02x}" if ord(char) < 0x80 else f"\\u{ord(char):04x}")
        else:
            quoted.append(f"\\U{ord(char):08x}")
    return '"' + "".join(quoted) + '"'


# Functions.


_Call = Callable[[list[Value], _Budget], Value]

_SHORT_CIRCUIT: Final = frozenset({"and", "or"})


def _arity(name: str, arguments: Sequence[Value], count: int) -> None:
    if len(arguments) != count:
        raise TemplateError(f"`{name}` takes {count} argument{'s' if count != 1 else ''}, not {len(arguments)}.")


def _string_argument(name: str, value: Value) -> str:
    if not isinstance(value, str):
        raise TemplateError(f"`{name}` needs text, not a {_go_type(value)}.")
    return value


def _float_argument(name: str, value: Value) -> float:
    # Prometheus's ConvertToFloat: a number, or text Go's strconv.ParseFloat reads.
    if isinstance(value, bool) or value is None or isinstance(value, Mapping | LabelsData | _NoValue):
        raise TemplateError(f"`{name}` needs a number, not a {_go_type(value)}.")
    if isinstance(value, int | float):
        return float(value)
    if value != value.strip() or "_" in value or not value.isascii():
        raise TemplateError(f"`{name}` cannot read {value!r} as a number.")
    try:
        number = float(value)
    except ValueError:
        raise TemplateError(f"`{name}` cannot read {value!r} as a number.") from None
    # ParseFloat refuses a number too large for a float64 but reads "inf" and "infinity".
    if math.isinf(number) and value.lstrip("+-").lower() not in ("inf", "infinity"):
        raise TemplateError(f"`{name}` cannot read {value!r} as a number.")
    return number


def _unary(name: str, function: Callable[[Value], Value], *, prints_no_value: bool = False) -> _Call:
    def call(arguments: list[Value], budget: _Budget) -> Value:
        _arity(name, arguments, 1)
        if prints_no_value and isinstance(arguments[0], _NoValue):
            return ""
        if isinstance(arguments[0], str):
            # Reading text, such as a humanize function parsing a number, may return far less than it reads.
            budget.step(len(arguments[0]))
        result = function(arguments[0])
        if isinstance(result, str):
            budget.spend(result)
        return result

    return call


def _scaled_up(number: float, base: int, prefixes: Sequence[str]) -> str:
    prefix = ""
    for candidate in prefixes:
        if abs(number) < base:
            break
        prefix = candidate
        number /= base
    return format_float(number, "g", 4) + prefix


def _scaled_down(number: float) -> str:
    prefix = ""
    for candidate in ("m", "u", "n", "p", "f", "a", "z", "y"):
        if abs(number) >= 1:
            break
        prefix = candidate
        number *= 1000
    return format_float(number, "g", 4) + prefix


def _humanize(value: Value) -> str:
    number = _float_argument("humanize", value)
    if number == 0 or math.isnan(number) or math.isinf(number):
        return format_float(number, "g", 4)
    if abs(number) >= 1:
        return _scaled_up(number, 1000, ("k", "M", "G", "T", "P", "E", "Z", "Y"))
    return _scaled_down(number)


def _humanize_1024(value: Value) -> str:
    number = _float_argument("humanize1024", value)
    if abs(number) <= 1 or math.isnan(number) or math.isinf(number):
        return format_float(number, "g", 4)
    return _scaled_up(number, 1024, ("ki", "Mi", "Gi", "Ti", "Pi", "Ei", "Zi", "Yi"))


def _humanize_duration(value: Value) -> str:
    seconds = _float_argument("humanizeDuration", value)
    if math.isnan(seconds) or math.isinf(seconds):
        return format_float(seconds, "g", 4)
    if seconds == 0:
        return format_float(seconds, "g", 4) + "s"
    if abs(seconds) >= 1:
        sign = "-" if seconds < 0 else ""
        seconds = abs(seconds)
        if seconds >= 2**63:
            raise TemplateError("`humanizeDuration` got a number too large to read as a duration.")
        whole = int(seconds)
        days, hours, minutes, remainder = whole // 86400, whole // 3600 % 24, whole // 60 % 60, whole % 60
        if days:
            return f"{sign}{days}d {hours}h {minutes}m {remainder}s"
        if hours:
            return f"{sign}{hours}h {minutes}m {remainder}s"
        if minutes:
            return f"{sign}{minutes}m {remainder}s"
        return f"{sign}{format_float(seconds, 'g', 4)}s"
    return _scaled_down(seconds) + "s"


def _humanize_percentage(value: Value) -> str:
    return format_float(_float_argument("humanizePercentage", value) * 100, "g", 4) + "%"


def _pattern_options(*, captures: bool) -> re2.Options:
    options = re2.Options()
    options.max_mem = _MAX_PATTERN_MEMORY
    # RE2 otherwise writes a refused pattern to stderr, and a pattern can come from a label value.
    options.log_errors = False
    # Rebuilding captures can copy every group at each step of a repetition, which `match` never reads.
    options.never_capture = not captures
    return options


_PATTERN_OPTIONS: Final = _pattern_options(captures=True)
_MATCH_ONLY_OPTIONS: Final = _pattern_options(captures=False)


# A `\C` or `\B` after an even run of backslashes, so `\\C` (an escaped backslash, then C) is allowed.
_UNSUPPORTED_ESCAPE: Final = re2.compile(r"(?:^|[^\\])(?:\\\\)*\\[CB]")


def compile_pattern(pattern: str, work: RenderWork) -> re2._Regexp:
    """The pattern compiled for `match` or `reReplaceAll`, with the compile charged to `work`."""
    if len(pattern) > _MAX_PATTERN_CHARS:
        raise TemplateError(f"A regular expression can be at most {_MAX_PATTERN_CHARS} characters.")
    work.step(len(pattern) * _COMPILE_STEPS_PER_CHAR)
    return _compiled(pattern)


def _match_only_pattern(pattern: str, work: RenderWork) -> re2._Regexp:
    """The pattern with no capturing groups, for a search that only asks whether it matches."""
    compile_pattern(pattern, work)
    return _compiled_without_captures(pattern)


@functools.lru_cache(maxsize=64)
def _compiled_without_captures(pattern: str) -> re2._Regexp:
    # The capturing compile above already refused anything Go would not compile.
    return re2.compile(pattern, _MATCH_ONLY_OPTIONS)


@functools.lru_cache(maxsize=64)
def _compiled(pattern: str) -> re2._Regexp:
    try:
        regex = re2.compile(pattern, _PATTERN_OPTIONS)
    except re2.error:
        raise TemplateError(f"{pattern!r} is not a valid regular expression.") from None
    if _UNSUPPORTED_ESCAPE.search(pattern):
        # RE2's `\C` matches one byte of a character, which Go refuses too. RE2's `\B` also matches between
        # the bytes of a character, where Go never looks, so it is refused rather than matching differently.
        raise TemplateError(f"{pattern!r} uses `\\C` or `\\B`, which are not supported.")
    if any(not name.isascii() for name in regex.groupindex):
        raise TemplateError(f"{pattern!r} names a group with a character other than a letter, digit or `_`.")
    # RE2 leaves a group under `{0}` out of the program, but the binding still builds a span for it on each match.
    if regex.groups > _MAX_PATTERN_GROUPS:
        raise TemplateError(f"{pattern!r} has more than {_MAX_PATTERN_GROUPS} groups.")
    if regex.programsize > _MAX_PATTERN_PROGRAM:
        raise TemplateError(f"{pattern!r} is too complex. Use a shorter regular expression.")
    return regex


_GROUP_REFERENCE: Final = re2.compile(r"\$(?:\{([\p{L}\p{Nd}_]+)\}|([\p{L}\p{Nd}_]+)|(\$))")


def _replacement_pieces(replacement: str, regex: re2._Regexp) -> tuple[str | int, ...]:
    """The replacement's literal text and group numbers, read once for every match.

    Go's Regexp.Expand: $1, ${1}, $name and ${name}, with $$ for a dollar. A reference to no group is empty.
    """
    # The binding rebuilds its name map on every lookup by name, so names become numbers here.
    group_numbers = regex.groupindex
    pieces: list[str | int] = []
    position = 0
    for reference in _GROUP_REFERENCE.finditer(replacement):
        pieces.append(replacement[position : reference.start()])
        name = reference.group(1) or reference.group(2)
        if reference.group(3):
            pieces.append("$")
        elif name is not None and name.isascii() and name.isdigit() and (name == "0" or not name.startswith("0")):
            # Go reads only ASCII digits without a leading zero as a group number, and anything else as a name.
            if _decimal(name) <= regex.groups:
                pieces.append(_decimal(name))
        elif name is not None and name in group_numbers:
            pieces.append(group_numbers[name])
        position = reference.end()
    pieces.append(replacement[position:])
    return tuple(piece for piece in pieces if piece != "")


def _expand(pieces: Sequence[str | int], match: re2._Match, budget: _Budget, parts: list[str]) -> None:
    # A group that matched nothing still costs a step, so a long run of them is bounded too.
    budget.step(len(pieces))
    for piece in pieces:
        parts.append(budget.spend(piece if isinstance(piece, str) else match.group(piece) or ""))


def _re_replace_all(arguments: list[Value], budget: _Budget) -> Value:
    _arity("reReplaceAll", arguments, 3)
    pattern, replacement, text = (_string_argument("reReplaceAll", argument) for argument in arguments)
    regex = compile_pattern(pattern, budget.work)
    pieces: tuple[str | int, ...] | None = None
    # finditer finds the matches Go's ReplaceAllString finds. Go does not replace an empty match that
    # starts where the previous match ended, unless it is at the start of the text.
    parts: list[str] = []
    last_match_end = 0
    budget.scan(len(text), regex)
    for match in regex.finditer(text):
        start, end = match.span()
        budget.scan(len(text) - end, regex)
        budget.step(regex.groups + 1)
        parts.append(budget.spend(text[last_match_end:start]))
        if end > last_match_end or start == 0:
            if pieces is None:
                budget.step(len(replacement))
                pieces = _replacement_pieces(replacement, regex)
            _expand(pieces, match, budget, parts)
        last_match_end = end
    parts.append(budget.spend(text[last_match_end:]))
    return "".join(parts)


def _match(arguments: list[Value], budget: _Budget) -> Value:
    _arity("match", arguments, 2)
    pattern, text = (_string_argument("match", argument) for argument in arguments)
    regex = _match_only_pattern(pattern, budget.work)
    budget.scan(len(text), regex)
    return regex.search(text) is not None


def _printf(arguments: list[Value], budget: _Budget) -> Value:
    if not arguments:
        raise TemplateError("`printf` needs a format.")
    return sprintf(_string_argument("printf", arguments[0]), arguments[1:], budget)


def _print(arguments: list[Value], budget: _Budget) -> Value:
    return _sprint(arguments, budget)


def _length(arguments: list[Value], budget: _Budget) -> Value:
    _arity("len", arguments, 1)
    value = arguments[0]
    if isinstance(value, str):
        if value.isascii():
            return len(value)
        budget.step(len(value))
        return len(value.encode())
    if isinstance(value, Mapping):
        return len(value)
    raise TemplateError(f"`len` cannot measure a {_go_type(value)}.")


def _not(arguments: list[Value], budget: _Budget) -> Value:
    _arity("not", arguments, 1)
    return not _truth(arguments[0])


def _comparable(name: str, left: Value, right: Value, ordered: bool) -> None:
    allowed: tuple[type, ...] = (str, int, float) if ordered else (str, int, float, bool)
    for value in (left, right):
        if not isinstance(value, allowed) or isinstance(value, bool) and ordered:
            raise TemplateError(f"`{name}` cannot compare a {_go_type(value)}.")
    if _go_type(left) != _go_type(right):
        raise TemplateError(f"`{name}` cannot compare a {_go_type(left)} with a {_go_type(right)}.")


def _eq(arguments: list[Value], budget: _Budget) -> Value:
    if len(arguments) < 2:
        raise TemplateError("`eq` needs at least two arguments.")
    if any(isinstance(argument, _NoValue) for argument in arguments):
        return False
    first = arguments[0]
    for other in arguments[1:]:
        _comparable("eq", first, other, ordered=False)
        _charge_comparison(first, other, budget)
    return any(first == other for other in arguments[1:])


def _charge_comparison(left: Value, right: Value, budget: _Budget) -> None:
    # Two texts with a long common start are read up to the shorter one's end, for a one-word answer.
    if isinstance(left, str) and isinstance(right, str):
        budget.step(min(len(left), len(right)))


def _ordering(name: str, compare: Callable[[str | int | float, str | int | float], object]) -> _Call:
    def call(arguments: list[Value], budget: _Budget) -> Value:
        _arity(name, arguments, 2)
        left, right = arguments
        if isinstance(left, _NoValue) or isinstance(right, _NoValue):
            # Like NaN, no value is unequal to everything and neither above nor below anything.
            return name == "ne"
        _comparable(name, left, right, ordered=name != "ne")
        _charge_comparison(left, right, budget)
        assert isinstance(left, str | int | float) and isinstance(right, str | int | float)
        return bool(compare(left, right))

    return call


def _simple_case(text: str, convert: Callable[[str], str]) -> str:
    # Go maps each character to one character, where Python turns `ß` into `SS`.
    return "".join(mapped if len(mapped := convert(char)) == 1 else char for char in text)


_FUNCTIONS: Final[Mapping[str, _Call]] = {
    "not": _not,
    "eq": _eq,
    "ne": _ordering("ne", operator.ne),
    "lt": _ordering("lt", operator.lt),
    "le": _ordering("le", operator.le),
    "gt": _ordering("gt", operator.gt),
    "ge": _ordering("ge", operator.ge),
    "len": _length,
    "print": _print,
    "printf": _printf,
    "humanize": _unary("humanize", _humanize, prints_no_value=True),
    "humanize1024": _unary("humanize1024", _humanize_1024, prints_no_value=True),
    "humanizeDuration": _unary("humanizeDuration", _humanize_duration, prints_no_value=True),
    "humanizePercentage": _unary("humanizePercentage", _humanize_percentage, prints_no_value=True),
    "reReplaceAll": _re_replace_all,
    "match": _match,
    "toUpper": _unary("toUpper", lambda value: _simple_case(_string_argument("toUpper", value), str.upper)),
    "toLower": _unary("toLower", lambda value: _simple_case(_string_argument("toLower", value), str.lower)),
}
