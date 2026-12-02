import re
import inspect
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from typing import Any, TypeVar, cast
from urllib.parse import ParseResult, SplitResult, quote, unquote, unquote_plus, urlparse, urlsplit

from django.utils.datastructures import MultiValueDict

REDACTED = "[REDACTED]"

_Text = TypeVar("_Text")
_Key = TypeVar("_Key")

CREDENTIAL_QUERY_PARAMS = frozenset(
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
        "code",
        "signature",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "x-goog-signature",
        "x-goog-credential",
        "sig",
        "key",
        "apikey",
        "api-key",
        "appid",
        "auth",
        "authorization",
        "auth_token",
        "code_verifier",
        "client_assertion",
        "subject_token",
        "actor_token",
        "id_token_hint",
    }
)

CREDENTIAL_NAME_SUFFIX = re.compile(r"[_.-](?:secret|token|password|passwd|signature|credential|api[_-]?key)\Z")

_SCHEME = re.compile(r"[\x00-\x20]*([A-Za-z][A-Za-z0-9+.-]*):")
_SCHEME_RELATIVE = re.compile(r"[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.-]*:)?//")
_SPECIAL_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp"})
_SPECIAL_DELIMITER = re.compile(r"[/\\?#]")
_DELIMITER = re.compile(r"[/?#]")
_DIGITS = re.compile(r"[0-9]*")
_DROPPED_BY_PARSERS = str.maketrans("", "", "\t\r\n")

_START = r"(?:(?<=%[0-9A-Fa-f]{2})|\b)"
_UNDERSCORE = r"(?:_|%5[Ff])"
_HYPHEN = r"(?:-|%2[Dd])"


_ESCAPE = r"%(?!20|09|0[AaDd])[0-9A-Fa-f]{2}"
_KEY_ESCAPE = r"%(?:3[0-9]|[46][1-9A-Fa-f]|[57][0-9Aa]|5[Ff]|2[Dd])"


def _body(chars: str, escape: str = _KEY_ESCAPE) -> str:
    return rf"(?:[{chars}]|{escape})"


_SECRET_SHAPES = re.compile(
    rf"(?=[pgsx]){_START}(?:"
    rf"ph[sxarhe]{_UNDERSCORE}{_body('A-Za-z0-9')}+"
    rf"|gh[pousr]{_UNDERSCORE}{_body('A-Za-z0-9')}+"
    rf"|github{_UNDERSCORE}pat{_UNDERSCORE}{_body('A-Za-z0-9_')}+"
    rf"|sk{_HYPHEN}ant{_HYPHEN}{_body('A-Za-z0-9_-')}+"
    rf"|sk{_HYPHEN}{_body('A-Za-z0-9_-')}{{16,}}"
    rf"|xox[bpa]{_HYPHEN}{_body('A-Za-z0-9-')}+"
    r")"
)
_BEARER_TOKEN = re.compile(rf"(?=[Bb]){_START}(?i:bearer)(?:\s+|%20|\+)({_body('A-Za-z0-9._~+/=-', _ESCAPE)}+)")
_AUTHORIZATION_BEARER = re.compile(
    rf"(?=[Aa]){_START}((?i:authorization)[\"']?\s*+[:=]\s*+(?:[\"']\s*+)?)(?i:bearer)(?:\s++|%20|\+)"
    rf"{_body('A-Za-z0-9._~+/=-', _ESCAPE)}++"
)
_BEARER_TOKEN_IN_URL = re.compile(rf"(?=[Bb]){_START}(?i:bearer)(?:\s|%20|\+)+({_body('A-Za-z0-9._~/=-', _ESCAPE)}+)")
_DIGIT = re.compile(r"[0-9]")
_TOKEN_PUNCTUATION = re.compile(r"[.~+/=]")
_PERCENT_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_NESTED_USER_INFO = re.compile(
    r"(\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})(?:[^/\\?#&\s',]|,(?![A-Za-z_][A-Za-z0-9_.-]*=))*@"
)
_ENCODED_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}%3[Aa]%2[Ff]%2[Ff]")
_PARAM_MARK = re.compile(r"[=&]")
_JOINED_URL = re.compile(r",(?=[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})")
_REDIRECT_VALUE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}|[/\\]")
_TOKEN_VALUE = re.compile(r"(?:[A-Za-z0-9._~+/=:@*$?-]|%[0-9A-Fa-f]{2})*+")
_ENCODED_VALUE = re.compile(r"(?:[A-Za-z0-9._~+/=:@*$?-]|%[0-9A-Fa-f]{2}|\[REDACTED\])*+")
_NAME_IN_TEXT = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.%-")
_HOST_AFTER_AT = re.compile(r"[^/\\?#&=.:\[]*+[.:\[][^/\\?#&=]*+|localhost", re.IGNORECASE)
_ANSI_RESET = "\x1b[0m"
_MAX_NESTED_URLS = 4
_MAX_FIELD_DEPTH = 6
_MAX_DECODE_PASSES = 32
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_JSON_SCALARS = (bool, int, float, type(None))
_URL_REST = r"(?:[^\s\"<>`,]++|,(?![A-Za-z_][A-Za-z0-9_.-]*=|\[REDACTED\]=|[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}))*+"
_URL_IN_TEXT = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}" + _URL_REST)
_URL_CONTINUES = re.compile(_URL_REST)
_CREDENTIAL_FIELD_AHEAD = re.compile(r",([A-Za-z_][A-Za-z0-9_.-]*)=")


@dataclass(frozen=True)
class ScrubbedValue:
    text: str
    detail: str

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        return self.detail


@dataclass(frozen=True)
class ScrubbedOnRender:
    value: object

    def __str__(self) -> str:
        return _scrubbed_or_kept(str(self.value))

    def __repr__(self) -> str:
        return _scrubbed_or_kept(repr(self.value))


@dataclass(frozen=True, repr=False)
class ScrubbedSerializerOnRender(ScrubbedOnRender):
    depth: int

    def __structlog__(self) -> object:
        return _scrub_log_value(cast(Any, self.value).__structlog__(), self.depth)


def scrub_url_for_logs(value: object) -> str:
    return _scrub_url(_as_text(value), in_text=False)


def scrub_log_text(text: _Text) -> _Text:
    if not isinstance(text, str):
        return text
    if ":/" in text or ":\\" in text:
        return cast(_Text, _scrub_urls_in_text(text))
    return cast(_Text, _redact_prose(text))


def _redact_prose(text: str) -> str:
    return _redact_secret_shapes(_AUTHORIZATION_BEARER.sub(rf"\1{REDACTED}", text), _BEARER_TOKEN, _looks_like_token)


def scrub_log_event(
    _logger: object, _method_name: str, event_dict: MutableMapping[str, Any], kept: frozenset[str] = frozenset()
) -> MutableMapping[str, Any]:
    suffixes: dict[object, int] = {}
    for key in list(event_dict):
        if key == "exc_info" or key in kept:
            continue
        value = _scrub_log_value(event_dict[key], depth=_MAX_FIELD_DEPTH)
        scrubbed_key = scrub_log_text(key)
        if scrubbed_key == key:
            event_dict[key] = value
        else:
            del event_dict[key]
            event_dict[_unique_key(scrubbed_key, event_dict.__contains__, suffixes)] = value
    return event_dict


def scrub_rendered_log(_logger: object, _method_name: str, rendered: Any) -> Any:
    if not isinstance(rendered, str) or "\x1b" not in rendered:
        return scrub_log_text(rendered)
    return "".join(_scrub_colored_line(line) for line in rendered.splitlines(keepends=True))


def _scrub_colored_line(line: str) -> str:
    plain = _ANSI_ESCAPE.sub("", line)
    scrubbed = scrub_log_text(plain)
    if scrubbed == plain or plain == line:
        return line if scrubbed == plain else scrubbed
    text = scrubbed.rstrip("\r\n")
    return text + _ANSI_RESET + scrubbed[len(text) :]


def _scrub_log_value(value: object, depth: int) -> object:
    try:
        return _scrub_readable_value(value, depth)
    except Exception:
        return value


def _scrub_readable_value(value: object, depth: int) -> object:
    if isinstance(value, str):
        return scrub_log_text(value)
    if isinstance(value, _JSON_SCALARS):
        return value
    if isinstance(value, ParseResult | SplitResult):
        url = value.geturl()
        scrubbed_url = scrub_log_text(url)
        return value if scrubbed_url == url else _parsed_like(value, scrubbed_url)
    if depth <= 0 and isinstance(value, dict | list | tuple):
        return value
    if isinstance(value, dict):
        pairs = list(_values_by_key(value).items())
        keys = [(key, _scrub_log_value(key, 0), item) for key, item in pairs]
        kept = {key for key, scrubbed_key, _ in keys if scrubbed_key is key or scrubbed_key == key}
        scrubbed_dict: dict[object, object] = {}
        suffixes: dict[object, int] = {}
        for key, scrubbed_key, item in keys:
            if key not in kept:
                scrubbed_key = _unique_key(scrubbed_key, lambda name: name in scrubbed_dict or name in kept, suffixes)
            scrubbed_dict[scrubbed_key] = _scrub_log_value(item, depth - 1)
        unchanged = len(scrubbed_dict) == len(value) and all(
            key in scrubbed_dict and _same(scrubbed_dict[key], item) for key, item in pairs
        )
        if unchanged:
            return value
        return scrubbed_dict if type(value) is dict else _rebuilt(value, scrubbed_dict)
    if isinstance(value, list | tuple):
        items = [_scrub_log_value(item, depth - 1) for item in value]
        if all(_same(scrubbed, item) for scrubbed, item in zip(items, value)):
            return value
        if isinstance(value, list):
            return items
        make = getattr(type(value), "_make", None)
        return make(items) if callable(make) else tuple(items)
    if inspect.getattr_static(value, "__structlog__", None) is not None:
        return ScrubbedSerializerOnRender(value, depth)
    return ScrubbedOnRender(value)


def _rebuilt(original: dict[object, object], items: dict[object, object]) -> object:
    try:
        rebuilt = type(original)(items)
        rebuilt_items = dict(_values_by_key(rebuilt).items())
        same_values = len(rebuilt_items) == len(items) and all(
            key in rebuilt_items and rebuilt_items[key] is item for key, item in items.items()
        )
    except Exception:
        same_values = False
    if same_values:
        return rebuilt
    return MultiValueDict(cast(dict[object, list[object]], items)) if isinstance(original, MultiValueDict) else items


def _values_by_key(mapping: dict[object, object]) -> dict[object, object]:
    return dict(mapping.lists()) if isinstance(mapping, MultiValueDict) else mapping


def _same(scrubbed: object, original: object) -> bool:
    return scrubbed is original or (isinstance(original, str) and scrubbed == original)


def _scrubbed_or_kept(text: str) -> str:
    try:
        return scrub_log_text(text)
    except Exception:
        return text


def _parsed_like(value: ParseResult | SplitResult, url: str) -> object:
    try:
        return urlparse(url) if isinstance(value, ParseResult) else urlsplit(url)
    except ValueError:
        return ScrubbedValue(url, url)


def _unique_key(key: _Key, taken: Callable[[object], bool], suffixes: dict[object, int]) -> _Key | str:
    if not taken(key):
        return key
    suffix = suffixes.get(key, 1)
    while taken(candidate := f"{key} ({suffix + 1})"):
        suffix += 1
    suffixes[key] = suffix + 1
    return candidate


def _scrub_urls_in_text(text: str) -> str:
    parts = []
    position = 0
    while (match := _URL_IN_TEXT.search(text, position)) is not None:
        end = _end_of_url(text, match.start(), match.end())
        parts += [_redact_prose(text[position : match.start()]), _scrub_url(text[match.start() : end], in_text=True)]
        position = end
    parts.append(_redact_prose(text[position:]))
    return "".join(parts)


def _end_of_url(text: str, start: int, end: int) -> int:
    if text.find("?", start, end) < 0 and text.find("#", start, end) < 0:
        return end
    while (field := _CREDENTIAL_FIELD_AHEAD.match(text, end)) is not None and _is_credential_name(field[1]):
        end = cast(re.Match[str], _URL_CONTINUES.match(text, field.end())).end()
    return end


def _scrub_url(text: str, in_text: bool, nesting: int = 0) -> str:
    before_fragment, hash_sign, fragment = _strip_user_info(text, in_text).partition("#")
    head, separator, query = before_fragment.partition("?")
    params = separator + _redact_credential_params(query, nesting, in_text)
    if (in_text or nesting) and hash_sign:
        params += hash_sign + _redact_credential_params(fragment, nesting, in_text)
    is_token = _url_token if in_text or nesting else _any_token
    return _redact_secret_shapes(_NESTED_USER_INFO.sub(r"\1", head), _BEARER_TOKEN, is_token) + _redact_secret_shapes(
        params, _BEARER_TOKEN_IN_URL, is_token
    )


def _redact_secret_shapes(text: str, bearer: re.Pattern[str], is_token: Callable[[str], bool]) -> str:
    if "bearer" in text.lower():
        text = bearer.sub(lambda match: REDACTED if is_token(match[1]) else match[0], text)
    return _SECRET_SHAPES.sub(REDACTED, text)


def _any_token(_token: str) -> bool:
    return True


def _url_token(token: str) -> bool:
    decoded = _decoded(token)
    return len(token) >= 16 or _DIGIT.search(decoded) is not None or _TOKEN_PUNCTUATION.search(decoded) is not None


def _looks_like_token(token: str) -> bool:
    return len(token) >= 16 and _DIGIT.search(_decoded(token)) is not None


def _decoded(token: str) -> str:
    return _PERCENT_ESCAPE.sub(lambda escape: chr(int(escape[1], 16)), token)


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        return ""


def _authority_start(text: str) -> tuple[int, bool] | None:
    scheme = _SCHEME.match(text)
    if scheme is not None and scheme[1].lower() in _SPECIAL_SCHEMES:
        start = scheme.end()
        while text[start : start + 1] in ("/", "\\"):
            start += 1
        return start, True
    prefix = _SCHEME_RELATIVE.match(text)
    return (prefix.end(), False) if prefix is not None else None


def _delimiter_after(text: str, start: int, special: bool) -> int:
    delimiter = (_SPECIAL_DELIMITER if special else _DELIMITER).search(text, start)
    return delimiter.start() if delimiter is not None else len(text)


def _has_invalid_port(authority: str) -> bool:
    authority = authority.translate(_DROPPED_BY_PARSERS)
    if ":" not in authority:
        return False
    if authority.startswith("["):
        host = authority
        port = authority[authority.find("]") + 1 :].removeprefix(":")
    else:
        host, _, port = authority.partition(":")
    return host == "" or _DIGITS.fullmatch(port) is None


def _strip_user_info(text: str, in_text: bool) -> str:
    authority = _authority_start(text)
    if authority is None:
        return text
    start, special = authority
    end = _delimiter_after(text, start, special)
    at = text.rfind("@", start, end)
    if at < 0 and (
        _has_invalid_port(text[start:end]) or (text.startswith("\\", end) and not _names_a_host(text[start:end]))
    ):
        following = text.find("@", end)
        fragment = text.find("#", end + 1)
        joined = following >= 0 and _JOINED_URL.search(text, start, following) is not None
        if (
            following >= 0
            and not joined
            and not _crosses_params(text, end, following)
            and (fragment < 0 or following < fragment)
        ):
            at = text.rfind("@", start, _delimiter_after(text, following, special))
            if at >= 0 and _HOST_AFTER_AT.fullmatch(text, at + 1, _delimiter_after(text, at + 1, special)) is None:
                at = -1
    if at < 0 or (in_text and _quote_in_user(text, start, at)):
        return text
    return text[:start] + text[at + 1 :]


def _names_a_host(authority: str) -> bool:
    host = authority.partition(":")[0].lower()
    return authority.startswith("[") or "." in host or host == "localhost"


def _quote_in_user(text: str, start: int, at: int) -> bool:
    quote = text.find("'", start, at)
    colon = text.find(":", start, at)
    return quote >= 0 and (colon < 0 or quote < colon)


def _crosses_params(text: str, end: int, following: int) -> bool:
    if text.startswith(("/", "\\"), end):
        return 0 <= text.find("?", end, following)
    return _PARAM_MARK.search(text, end, following) is not None


def _redact_credential_params(params: str, nesting: int, in_text: bool) -> str:
    if not params:
        return params
    params = _NESTED_USER_INFO.sub(r"\1", params)
    return "&".join(_redact_field(field, nesting, in_text) for field in params.split("&"))


def _redact_field(field: str, nesting: int, in_text: bool) -> str:
    parts = []
    position = 0
    equals = field.find("=")
    question = field.find("?")
    while True:
        if 0 <= equals < position:
            equals = field.find("=", position)
        if 0 <= question < position:
            question = field.find("?", position)
        if question >= 0 and (equals < 0 or question < equals):
            parts.append(field[position : question + 1])
            position = question + 1
            continue
        if equals < 0:
            parts.append(field[position:])
            break
        name = field[position:equals]
        value_start = equals + 1
        if _is_credential_name(_name_in_text(name) if in_text else name):
            if not in_text:
                parts.append(f"{name}={REDACTED}")
                break
            value_end = _value_end(_TOKEN_VALUE, field, value_start)
            parts.append(f"{name}={REDACTED if value_end > value_start else ''}")
            position = value_end
            continue
        if _ENCODED_URL.match(field, value_start):
            value_end = _value_end(_ENCODED_VALUE, field, value_start) if in_text else len(field)
            parts += [field[position:value_start], _scrub_encoded_url(field[value_start:value_end], nesting)]
            position = value_end
            continue
        nested = question if _REDIRECT_VALUE.match(field, value_start) else -1
        if nested < 0:
            parts.append(field[position:])
            break
        parts.append(field[position : nested + 1])
        position = nested + 1
    return "".join(parts)


def _value_end(value: re.Pattern[str], field: str, start: int) -> int:
    return cast(re.Match[str], value.match(field, start)).end()


def _name_in_text(name: str) -> str:
    start = len(name)
    while start > 0 and name[start - 1] in _NAME_IN_TEXT:
        start -= 1
    return name[start:]


def _is_credential_name(name: str) -> bool:
    decoded = unquote_plus(name.translate(_DROPPED_BY_PARSERS)).lower()
    return decoded in CREDENTIAL_QUERY_PARAMS or CREDENTIAL_NAME_SUFFIX.search(decoded) is not None


def _scrub_encoded_url(value: str, nesting: int) -> str:
    if nesting >= _MAX_NESTED_URLS:
        return value if _holds_no_credential(value) else REDACTED
    decoded = unquote(value)
    scrubbed = _scrub_url(decoded, in_text=False, nesting=nesting + 1)
    return value if scrubbed == decoded else quote(scrubbed, safe="[]", errors="surrogatepass")


def _holds_no_credential(value: str) -> bool:
    for _ in range(_MAX_DECODE_PASSES):
        decoded = unquote(value)
        if decoded == value:
            return scrub_log_text(value) == value
        value = decoded
    return False
