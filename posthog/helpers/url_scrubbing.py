import re
import uuid
import string
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import ParseResult, SplitResult, unquote

from structlog.typing import EventDict, WrappedLogger

REDACTED = "[REDACTED]"


def _read_credentials() -> dict[str, list[list[str]]]:
    credentials: dict[str, list[list[str]]] = {"name": [], "suffix": [], "param": [], "prefix": []}
    path = Path(__file__).resolve().parents[2] / "common" / "log-scrubbing" / "credentials.txt"
    for line in path.read_text().splitlines():
        kind, *values = line.split() or [""]
        if kind and not kind.startswith("#"):
            credentials[kind].append(values)
    return credentials


_CREDENTIALS = _read_credentials()
CREDENTIAL_NAMES = frozenset(name for name, *_ in _CREDENTIALS["name"])
CREDENTIAL_NAME_SUFFIX = re.compile(
    rf"[_.-](?:{'|'.join(re.escape(suffix) for suffix, *_ in _CREDENTIALS['suffix'])})\Z"
)


def _encodable_name(name: str) -> str:
    # A URL may percent-encode any letter of a parameter name, in either case, so each letter also matches its escapes.
    return "".join(f"(?:{re.escape(char)}|%{ord(char.lower()):02x}|%{ord(char.upper()):02x})" for char in name)


_AMBIGUOUS_NAMES = "|".join(_encodable_name(param) for param, *_ in _CREDENTIALS["param"])
_KEY_LENGTHS = {prefix: int(length) for prefix, length in _CREDENTIALS["prefix"]}

_MAX_DEPTH = 6
_SCHEMED_NAMES = frozenset({"authorization", "proxy-authorization"})
_PROJECT_TOKEN_NAMES = frozenset({"token", "api_token"})
_PUBLIC_TOKEN_FORMS = re.compile(r"phc_[A-Za-z0-9]+|[A-Za-z0-9_-]{4}\.\.\.[A-Za-z0-9_-]{4}|\*{8}")
# A session replay id is a UUID, which on-call needs to find the recording. A Django session key never is.
_REPLAY_SESSION_ID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
_COOKIE_NAMES = frozenset({"cookie", "set-cookie"})
# A quote can hide where a cookie header ends, so the rest of the header goes too, folded lines included.
_LINE_END = re.compile(r"\r?\n(?![ \t])|\r(?![\n \t])")
_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "_.%-")
_URL_PARAMETER_START = re.compile(r"(?:[?&#;]|%3[Ff]|%2[36])\Z")
_URL_SEPARATOR = re.compile(r"=|%3[Dd]")
_VALUE = r"[^\s&#\"'<>\\,;]+"
_QUOTE = r"\s*+(?:[bB]?\\?[\"']\s*+)?+"
_PARAM_START = r"(?:(?<=[?&#;])|(?<=%3[Ff])|(?<=%2[36]))"
_WORD_START = r"(?:(?<=%[0-9A-Fa-f]{2})|(?<![A-Za-z0-9_]))"

_NETLOC_USER_INFO = re.compile(r"(netloc=(?P<quote>['\"]))(?:\\.|(?!(?P=quote))[^\\])*@")
_USER_INFO = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]{0,31}:\\?/\\?/)(?:\\[^\s/?#]|[^\s/?#\"\\])*@")
_ASSIGNMENT = re.compile(
    rf"(?:{_PARAM_START}|(?<![A-Za-z0-9_.%-]))(?P<name>(?:[A-Za-z0-9_.-]|%(?!2[36]|3[DdFf])[0-9A-Fa-f]{{2}}){{1,48}}+)"
    rf"{_QUOTE}(?:[=:]|%3[Dd]){_QUOTE}"
)
_CREDENTIAL_VALUE = re.compile(rf"(?P<scheme>(?i:bearer|basic|token|digest)\s++)?+{_VALUE}")
_SECOND_WORD = re.compile(rf"[ \t]++({_VALUE})")
_SCHEME_WORD = re.compile(r"(?i:bearer|basic|token|digest)\Z")
_FIELD_NAME = re.compile(r"([A-Za-z0-9_.-]{1,48}+)[:=]")
_QUOTE_GAP = re.compile(r"[\"']\s++\Z")
_AMBIGUOUS_PARAM = re.compile(rf"{_PARAM_START}((?i:{_AMBIGUOUS_NAMES})(?:=|%3[Dd])){_VALUE}")
_BEARER = re.compile(rf"({_WORD_START}(?i:bearer)(?:\s++|%20|\+))([A-Za-z0-9._~+/=%-]{{16,}}+)")
# The longest prefix comes first, so `sk-ant-` is tried before `sk-`.
_KEY_PREFIXES = re.compile(
    rf"{_WORD_START}(?P<prefix>{'|'.join(re.escape(prefix) for prefix in sorted(_KEY_LENGTHS, key=len, reverse=True))})"
    r"(?P<key>[A-Za-z0-9_-]++(?:\.\.?+[A-Za-z0-9_-]++)*+)"
)


def scrub_log_text(text: str) -> str:
    text = _USER_INFO.sub(r"\1", text)
    text = _redact_assignments(text)
    text = _AMBIGUOUS_PARAM.sub(rf"\1{REDACTED}", text)
    text = _BEARER.sub(_redact_bearer, text)
    return _KEY_PREFIXES.sub(_redact_key, text)


def scrub_log_event(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict, kept: frozenset[str] = frozenset()
) -> EventDict:
    scrubbed: EventDict = {}
    for key, value in event_dict.items():
        if key in kept or key == "exc_info":
            scrubbed[key] = value
        else:
            scrubbed[scrub_log_text(key)] = _walk(key, value, 1)
    return scrubbed


def is_credential_name(name: str) -> bool:
    lowered = unquote(name).lower()
    return lowered in CREDENTIAL_NAMES or CREDENTIAL_NAME_SUFFIX.search(lowered) is not None


def _redact_assignments(text: str) -> str:
    parts: list[str] = []
    position = 0
    while (match := _ASSIGNMENT.search(text, position)) is not None:
        parts.append(text[position : match.end()])
        position = match.end()
        name = unquote(match["name"]).lower()
        if not is_credential_name(name):
            continue
        cookie_end = (
            _cookie_end(text, match.end("name"), position)
            if name in _COOKIE_NAMES and not _is_url_parameter(text, match)
            else None
        )
        if cookie_end is not None:
            parts.append(REDACTED)
            position = cookie_end
            continue
        if (value := _CREDENTIAL_VALUE.match(text, position)) is None:
            continue
        if name not in _COOKIE_NAMES and _QUOTE_GAP.search(match[0]) and _starts_credential_field(value[0]):
            continue
        # A sentence can end right after the id, so trailing punctuation does not count against it.
        if name == "sessionid" and _REPLAY_SESSION_ID.fullmatch(value[0].rstrip(".:)]")) is not None:
            continue
        authorization = name in _SCHEMED_NAMES
        scheme = value["scheme"] or ""
        custom_scheme = authorization and not scheme and value[0] != REDACTED
        if custom_scheme:
            end = _second_word_end(text, value.end())
        else:
            end = value.end()
        parts.append((scheme if authorization else "") + REDACTED)
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _header_end(text: str, start: int) -> int:
    line_end = _LINE_END.search(text, start)
    return line_end.start() if line_end else len(text)


def _next_line(text: str, line_end: int) -> int:
    return line_end + (2 if text.startswith("\r\n", line_end) else 1)


def _cookie_end(text: str, name_end: int, value_start: int) -> int | None:
    if value_start >= len(text):
        return None
    end = _header_end(text, name_end)
    if end <= value_start:
        end = _header_end(text, value_start)
    while end < len(text):
        tail = end
        while tail > value_start and text[tail - 1] in " \t\r\n":
            tail -= 1
        name = _name_at_line_end(text, value_start, tail)
        if not (is_credential_name(name) or _SCHEME_WORD.match(name) or name.lower() in _COOKIE_NAMES):
            break
        end = _header_end(text, _next_filled_line(text, end))
    return end


def _next_filled_line(text: str, line_end: int) -> int:
    start = _next_line(text, line_end)
    while True:
        i = start
        while i < len(text) and text[i] in " \t":
            i += 1
        if i == len(text) or text[i] not in "\r\n":
            return start
        start = _next_line(text, i)


def _name_at_line_end(text: str, start: int, end: int) -> str:
    def skip_quote(i: int) -> int:
        return i - 1 if i > start and text[i - 1] in "\"'" else i

    def skip_blanks(i: int) -> int:
        while i > start and text[i - 1] in " \t":
            i -= 1
        return i

    i = skip_blanks(skip_quote(end))
    if i > start and text[i - 1] in ":=":
        end = i - 1
    elif i - 3 >= start and text[i - 3 : i].upper() == "%3D":
        end = i - 3
    end = skip_quote(skip_blanks(end))
    name_start = end
    while name_start > max(start, end - 48) and text[name_start - 1] in _NAME_CHARS:
        name_start -= 1
    return text[name_start:end]


def _starts_credential_field(value: str) -> bool:
    field = _FIELD_NAME.match(value)
    return field is not None and is_credential_name(field[1])


def _is_url_parameter(text: str, match: re.Match[str]) -> bool:
    # In a URL, a `;` after the value starts the next parameter, not another cookie. A header name takes `:` instead.
    start = match.start("name")
    return (
        _URL_PARAMETER_START.search(text, max(0, start - 3), start) is not None
        and _URL_SEPARATOR.search(text, match.end("name"), match.end()) is not None
    )


def _second_word_end(text: str, start: int) -> int:
    word = _SECOND_WORD.match(text, start)
    if word is None or _SCHEME_WORD.match(word[1]) is not None:
        return start
    assignment = _ASSIGNMENT.match(text, word.start(1))
    return start if assignment is not None and is_credential_name(unquote(assignment["name"])) else word.end()


def _redact_key(match: re.Match[str]) -> str:
    return REDACTED if len(match["key"]) >= _KEY_LENGTHS[match["prefix"]] else match[0]


def _redact_bearer(match: re.Match[str]) -> str:
    token = unquote(match[2])
    mixed_case = re.search(r"[a-z]", token) is not None and re.search(r"[A-Z]", token[1:]) is not None
    return match[1] + REDACTED if re.search(r"[0-9]", token) is not None or mixed_case else match[0]


def _walk(key: object, value: object, depth: int) -> object:
    name = key.decode(errors="replace") if isinstance(key, bytes) else key
    try:
        if isinstance(name, str) and is_credential_name(name):
            return value if _cannot_hold_credential(name.lower(), value) else REDACTED
        if depth > _MAX_DEPTH:
            return REDACTED
        return _walk_value(value, depth)
    except Exception:
        return REDACTED


def _cannot_hold_credential(name: str, value: object) -> bool:
    if isinstance(value, str):
        if name == "sessionid":
            return _REPLAY_SESSION_ID.fullmatch(value) is not None
        return name in _PROJECT_TOKEN_NAMES and _PUBLIC_TOKEN_FORMS.fullmatch(value) is not None
    return value is None or isinstance(value, bool) or (name == "sessionid" and isinstance(value, uuid.UUID))


def _walk_value(value: object, depth: int) -> object:
    if isinstance(value, str):
        return scrub_log_text(value if issubclass(type(value), str) else str(value))
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, SplitResult | ParseResult):
        return scrub_log_text(value.geturl())
    if not isinstance(value, dict | list | tuple) and hasattr(type(value), "__structlog__"):
        return _ScrubbedObject(value)
    if isinstance(value, Mapping):
        return {_scrub_key(key): _walk(key, item, depth + 1) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_walk(name, item, depth + 1) for name, item in zip(_field_names(value), value)]
    return _ScrubbedObject(value)


def _field_names(value: list[object] | tuple[object, ...]) -> list[str | None]:
    fields = getattr(type(value), "_fields", None)
    if isinstance(fields, tuple) and len(fields) == len(value):
        return list(fields)
    return [None] * len(value)


class _ScrubbedObject:
    __slots__ = ("_value",)

    def __init__(self, value: object) -> None:
        self._value = value

    def __repr__(self) -> str:
        return _render(repr, self._value)

    def __str__(self) -> str:
        return _render(str, self._value)

    def __structlog__(self) -> object:
        try:
            hook = self._value.__structlog__  # type: ignore[attr-defined]
        except AttributeError:
            return repr(self)
        except Exception:
            return REDACTED
        try:
            return _walk_value(hook(), 1)
        except Exception:
            return REDACTED


def _render(render: Callable[[object], str], value: object) -> str:
    try:
        return scrub_log_text(_NETLOC_USER_INFO.sub(r"\1", render(value)))
    except Exception:
        return REDACTED


def _scrub_key(key: object) -> object:
    if key is None or isinstance(key, (bool, int, float)):
        return key
    return scrub_log_text(_NETLOC_USER_INFO.sub(r"\1", _key_text(key)))


def _key_text(key: object) -> str:
    if isinstance(key, str):
        return key
    if isinstance(key, SplitResult | ParseResult):
        return key.geturl()
    if type(key) is tuple:
        parts = [_key_part(item) for item in key]
        return f"({', '.join(parts)}{',' if len(parts) == 1 else ''})"
    return repr(key)


def _key_part(item: object) -> str:
    if isinstance(item, SplitResult | ParseResult):
        return repr(item.geturl())
    return _key_text(item) if type(item) is tuple else repr(item)
