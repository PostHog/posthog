import re
import uuid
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
# A header holds several cookies, so the rest of the first value and the pairs after it go too. A cookie value takes
# any character RFC 6265 allows. A `'` before a space, punctuation, a field name or the end closes a quoted log string.
# A quoted value can hold spaces and Django's escapes, as in `"Acme\054 Inc."`.
_COOKIE_QUOTED = r"(?:\"[^\"\\;,\r\n]*+(?:\\(?:[0-7]{3}|[\"\\])[^\"\\;,\r\n]*+)*+\"(?![^\s;,\"'\\])|\\\"[^\"\\;,\r\n]*+\\\"(?![^\s;,\"'\\])|(?:\"[^\"\s;,\\]*+\"|\\\"[^\"\s;,\\]*+\\\")(?=[A-Za-z0-9_.-]*+(?:[;,]|\Z|\s(?!\s*+[:=])))|\\?\"(?=[^\s;,\"'\\]))"
_COOKIE_UNQUOTED = r"(?:[^\s;,\"'\\]|'(?![\s,;:)\]}]|\Z|[^\s\w;,\"']{0,8}+[A-Za-z][\w.-]{0,47}+:\s))*+"
_QUOTED_COOKIE_UNQUOTED = (
    r"(?:[^\s;,\"'\\]|'(?![\s,;:)\]}]|\Z|[^\s\w;,\"']{1,8}+[A-Za-z][\w.-]{0,47}+:|[A-Za-z][\w.-]{0,47}+:\s))*+"
)
_COOKIE_REST, _QUOTED_COOKIE_REST = (
    re.compile(rf"(?:(?<==){_COOKIE_QUOTED})?+{u}(?:(?:;[ \t]*+)++[^\s;=,\"'<>\\]++={_COOKIE_QUOTED}?+{u})*+")
    for u in (_COOKIE_UNQUOTED, _QUOTED_COOKIE_UNQUOTED)
)
_QUOTE_FIELD = re.compile(
    r"(?:(?<==)(?:\"[^\"\s;,\\]*+\"|\\\"[^\"\s;,\\]*+\\\")|(?<=[\s=:])\[REDACTED\])(')[^\s\w;,\"']{0,8}+([A-Za-z][\w.-]{0,47}+)[ \t]*+:"
)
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
_FIELD_START = re.compile(r"\s++[\w.-]++[:=]")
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
    rewound_end = 0
    field: re.Match[str] | None = None
    searched = False
    while (match := _ASSIGNMENT.search(text, position)) is not None:
        parts.append(text[position : match.end()])
        position = match.end()
        name = unquote(match["name"]).lower()
        if not is_credential_name(name) or (value := _CREDENTIAL_VALUE.match(text, position)) is None:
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
        elif name in _COOKIE_NAMES and not _is_url_parameter(text, match):
            # A rewound span is not read again for each `cookie` inside it, so the scan stays linear.
            before, after = (
                text[match.start("name") - 1 : match.start("name")],
                text[match.end("name") : match.end("name") + 1],
            )
            quoted = before == "'" and after != "'"
            if not searched or (field is not None and field.start() < position):
                field, searched = _next_credential_field(text, position), True
            quote = field.start(1) if field else len(text)
            rest = (_QUOTED_COOKIE_REST if quoted else _COOKIE_REST).match(
                text, value.end(), min(len(text), quote + 128)
            )
            scanned = min(rest.end() if rest else value.end(), quote)
            pair_start = _open_pair_start(text, position, scanned) if position >= rewound_end else None
            end = scanned if pair_start is None else pair_start
            if end < scanned:
                rewound_end = scanned
            if end == position:
                continue
        else:
            end = value.end()
        parts.append((scheme if authorization else "") + REDACTED)
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _open_pair_start(text: str, value_start: int, end: int) -> int | None:
    # A space cuts `authorization=Basic <credential>` or a quoted value short, so the assignment scan reads that
    # pair again.
    if end >= len(text) or not text[end].isspace():
        return None
    separator = text.rfind(";", value_start, end)
    pair_start = value_start if separator < 0 else separator + 1
    if separator < 0 and text[value_start - 1 : value_start] == "=":
        name, equals, value = "cookie", "=", text[pair_start:end]
    else:
        name, equals, value = text[pair_start:end].lstrip(" \t").partition("=")
    if not equals or (
        value
        and value != REDACTED
        and not (value.startswith(('"', "'", "\\")) and '"' not in value.lstrip("\\")[1:])
        and not (_SCHEME_WORD.match(value) and not _FIELD_START.match(text, end))
        and unquote(name).lower() not in _SCHEMED_NAMES
    ):
        return None
    if separator < 0:
        return value_start
    return value_start + len(text[value_start:separator].rstrip("; \t"))


# The cookie scan stops at this field, so later cookies reuse the result.
def _next_credential_field(text: str, start: int) -> re.Match[str] | None:
    for field in _QUOTE_FIELD.finditer(text, start):
        if is_credential_name(field[2]) and (field[0][0] == "[" or _opens_cookie_value(text, field.start())):
            return field
    return None


def _opens_cookie_value(text: str, quote: int) -> bool:
    name = quote - 1
    while name > 0 and not (text[name - 1].isspace() or text[name - 1] in ";=,\"'<>\\"):
        name -= 1
    if name == quote - 1:
        return False
    return not (name > 0 and text[name - 1] == '"' and text.endswith(("=", "=\\"), 0, name - 1))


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
