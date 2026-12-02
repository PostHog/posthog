import re
from collections.abc import Callable, Mapping
from urllib.parse import ParseResult, SplitResult, unquote

from structlog.typing import EventDict, WrappedLogger

REDACTED = "[REDACTED]"

AMBIGUOUS_NAMES = frozenset({"code", "key", "sig", "auth", "appid"})
CREDENTIAL_NAMES = frozenset(
    {
        "token",
        "api_key",
        "personal_api_key",
        "access_token",
        "refresh_token",
        "id_token",
        "client_secret",
        "secret",
        "password",
        "passwd",
        "signature",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "x-goog-signature",
        "x-goog-credential",
        "apikey",
        "api-key",
        "authorization",
        "proxy-authorization",
        "auth_token",
        "code_verifier",
        "client_assertion",
        "subject_token",
        "actor_token",
        "id_token_hint",
    }
)
CREDENTIAL_NAME_SUFFIX = re.compile(r"[_.-](?:secret|token|password|passwd|signature|credential|api[_-]?key)\Z")

_MAX_DEPTH = 6
_SCHEMED_NAMES = frozenset({"authorization", "proxy-authorization"})
_PROJECT_TOKEN_NAMES = frozenset({"token", "api_token"})
_PUBLIC_TOKEN_FORMS = re.compile(r"phc_[A-Za-z0-9]+|[A-Za-z0-9_-]{4}\.\.\.[A-Za-z0-9_-]{4}|\*{8}")
_VALUE = r"[^\s&#\"'<>\\,;]+"
_QUOTE = r"\s*+(?:\\?[\"']\s*+)?+"
_PARAM_START = r"(?:(?<=[?&#;])|(?<=%3[Ff])|(?<=%2[36]))"
_WORD_START = r"(?:(?<=%[0-9A-Fa-f]{2})|(?<![A-Za-z0-9_]))"

_NETLOC_USER_INFO = re.compile(r"(netloc=['\"])[^'\"@]*@")
_USER_INFO = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]{0,31}:\\?/\\?/)(?:\\[^\s/?#]|[^\s/?#\"\\])*@")
_ASSIGNMENT = re.compile(
    rf"(?:{_PARAM_START}|(?<![A-Za-z0-9_.%-]))(?P<name>(?:[A-Za-z0-9_.-]|%(?!2[36]|3[DdFf])[0-9A-Fa-f]{{2}}){{1,48}}+)"
    rf"{_QUOTE}(?:[=:]|%3[Dd]){_QUOTE}"
)
_CREDENTIAL_VALUE = re.compile(rf"(?P<scheme>(?i:bearer|basic|token|digest)\s++)?+{_VALUE}")
_SECOND_WORD = re.compile(rf"[ \t]++({_VALUE})")
_SCHEME_WORD = re.compile(r"(?i:bearer|basic|token|digest)\Z")
_AMBIGUOUS_PARAM = re.compile(rf"{_PARAM_START}((?i:code|key|sig|auth|appid)(?:=|%3[Dd])){_VALUE}")
_BEARER = re.compile(rf"({_WORD_START}(?i:bearer)(?:\s++|%20|\+))([A-Za-z0-9._~+/=%-]{{16,}}+)")
_SECRET_SHAPES = re.compile(
    rf"{_WORD_START}(?:"
    r"ph[sxarhe]_[A-Za-z0-9]+|gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|"
    r"sk-ant-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{16,}|xox[bpa]-[A-Za-z0-9-]+)"
)


def scrub_log_text(text: str) -> str:
    text = _USER_INFO.sub(r"\1", text)
    text = _redact_assignments(text)
    text = _AMBIGUOUS_PARAM.sub(rf"\1{REDACTED}", text)
    text = _BEARER.sub(_redact_bearer, text)
    return _SECRET_SHAPES.sub(REDACTED, text)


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
    lowered = name.lower()
    return lowered in CREDENTIAL_NAMES or CREDENTIAL_NAME_SUFFIX.search(lowered) is not None


def _redact_assignments(text: str) -> str:
    parts: list[str] = []
    position = 0
    while (match := _ASSIGNMENT.search(text, position)) is not None:
        parts.append(text[position : match.end()])
        position = match.end()
        name = unquote(match["name"]).lower()
        if not is_credential_name(name) or (value := _CREDENTIAL_VALUE.match(text, position)) is None:
            continue
        authorization = name in _SCHEMED_NAMES
        scheme = value["scheme"] or ""
        parts.append((scheme if authorization else "") + REDACTED)
        custom_scheme = authorization and not scheme and value[0] != REDACTED
        position = _second_word_end(text, value.end()) if custom_scheme else value.end()
    parts.append(text[position:])
    return "".join(parts)


def _second_word_end(text: str, start: int) -> int:
    word = _SECOND_WORD.match(text, start)
    if word is None or _SCHEME_WORD.match(word[1]) is not None:
        return start
    assignment = _ASSIGNMENT.match(text, word.start(1))
    return start if assignment is not None and is_credential_name(unquote(assignment["name"])) else word.end()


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
        return name in _PROJECT_TOKEN_NAMES and _PUBLIC_TOKEN_FORMS.fullmatch(value) is not None
    return value is None or isinstance(value, bool)


def _walk_value(value: object, depth: int) -> object:
    if isinstance(value, str):
        return scrub_log_text(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, SplitResult | ParseResult):
        return scrub_log_text(value.geturl())
    if not isinstance(value, dict | list | tuple) and hasattr(type(value), "__structlog__"):
        return _ScrubbedObject(value)
    if isinstance(value, dict):
        walked = {_scrub_key(key): _walk(key, item, depth + 1) for key, item in value.items()}
        return walked if type(value) is dict else _ScrubbedDict(walked, value)
    if isinstance(value, Mapping):
        return _ScrubbedObject(value)
    if isinstance(value, list | tuple):
        items = [_walk(None, item, depth + 1) for item in value]
        return items if type(value) in (list, tuple) else _ScrubbedSequence(items, value)
    return _ScrubbedObject(value)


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


class _RendersItsSource:
    _source: object

    def __repr__(self) -> str:
        return _render(repr, self._source)

    def __str__(self) -> str:
        return _render(str, self._source)


class _ScrubbedDict(_RendersItsSource, dict):
    def __init__(self, items: dict[object, object], source: object) -> None:
        super().__init__(items)
        self._source = source


class _ScrubbedSequence(_RendersItsSource, list):
    def __init__(self, items: list[object], source: object) -> None:
        super().__init__(items)
        self._source = source


def _render(render: Callable[[object], str], value: object) -> str:
    try:
        return scrub_log_text(_NETLOC_USER_INFO.sub(r"\1", render(value)))
    except Exception:
        return REDACTED


def _scrub_key(key: object) -> object:
    if key is None or isinstance(key, (bool, int, float)):
        return key
    return scrub_log_text(_key_text(key))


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
