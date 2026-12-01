import re
import inspect
from bisect import bisect_left
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from typing import Any, TypeVar, cast
from urllib.parse import ParseResult, SplitResult, quote, unquote, unquote_plus, urlparse, urlsplit

REDACTED = "[REDACTED]"

_Text = TypeVar("_Text")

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
_BEARER_TOKEN_IN_URL = re.compile(rf"(?=[Bb]){_START}(?i:bearer)(?:\s|%20|\+)+({_body('A-Za-z0-9._~/=-', _ESCAPE)}+)")
_DIGIT = re.compile(r"[0-9]")
_TOKEN_PUNCTUATION = re.compile(r"[._~/=-]")
_PERCENT_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_CLOSING_BRACKET = {
    "(": re.compile(r"\)(?=[\s,;]|:(?![0-9])|\Z)"),
    "[": re.compile(r"\](?=[\s,;]|:(?![0-9])|\Z)"),
    "{": re.compile(r"\}(?=[\s,;]|:(?![0-9])|\Z)"),
}
_NESTED_USER_INFO = re.compile(
    r"(\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})(?:[^/\\?#&\s',]|,(?![A-Za-z_][A-Za-z0-9_.-]*=))*@"
)
_ENCODED_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}%3[Aa]%2[Ff]%2[Ff]")
_WHITESPACE = re.compile(r"\s")
_CLOSING_QUOTE_FOLLOWER = re.compile(r"[\s\"<>`,;:)\]}]|\Z")
_HOST_THEN_FIELD = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}(?:[^/\\?#@,\s]*@)?(?:\[[0-9A-Fa-f:.]*\]|[^/\\?#@:,\s]*)(?::[0-9]*)?(?=,[A-Za-z_][A-Za-z0-9_.-]*=)"
)
_PARAM_MARK = re.compile(r"[=&]")
_JOINED_URL = re.compile(r",(?=[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})")
_CREDENTIAL_END_IN_TEXT = re.compile(r",(?=[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}|[A-Za-z_][A-Za-z0-9_.-]*=)")
_REDIRECT_VALUE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}|[/\\]")
_PATH_BEFORE_AT = re.compile(r"[/\\][^/\\]*[/\\]")
_AUTHORITY_ENDED = re.compile(r"[^:]*:[/\\]{2}[^/\\?#]*[/\\?#]")
_ANSI_RESET = "\x1b[0m"
_MAX_NESTED_URLS = 4
_MAX_FIELD_DEPTH = 6
_MAX_DECODE_PASSES = 32
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_JSON_SCALARS = (bool, int, float, type(None))
_URL_START = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}(?=[^\s'\"<>`])")
_URL_STOP = re.compile(r"[\s'\"<>`]")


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


@dataclass(frozen=True)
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
    return _redact_secret_shapes(text, _BEARER_TOKEN, _looks_like_token)


def scrub_log_event(
    _logger: object, _method_name: str, event_dict: MutableMapping[str, Any], kept: frozenset[str] = frozenset()
) -> MutableMapping[str, Any]:
    suffixes: dict[Any, int] = {}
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
        keys = [(key, _scrub_log_value(key, 0), item) for key, item in value.items()]
        kept = {key for key, scrubbed_key, _ in keys if scrubbed_key is key or scrubbed_key == key}
        scrubbed_dict: dict[object, object] = {}
        suffixes: dict[Any, int] = {}
        for key, scrubbed_key, item in keys:
            if key not in kept:
                scrubbed_key = _unique_key(scrubbed_key, lambda name: name in scrubbed_dict or name in kept, suffixes)
            scrubbed_dict[scrubbed_key] = _scrub_log_value(item, depth - 1)
        unchanged = len(scrubbed_dict) == len(value) and all(
            key in scrubbed_dict and _same(scrubbed_dict[key], item) for key, item in value.items()
        )
        return value if unchanged else scrubbed_dict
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


def _unique_key(key: Any, taken: Callable[[Any], bool], suffixes: dict[Any, int]) -> Any:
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
    next_space = next_at = next_stop = -1
    closings: dict[str, int] = {}
    while (match := _URL_START.search(text, position)) is not None:
        start = match.start()
        if next_stop < start:
            stop = _URL_STOP.search(text, match.end())
            next_stop = stop.start() if stop is not None else len(text)
        end = next_stop
        opener = text[start - 1 : start]
        closing = _closing_bracket(text, opener, match.end(), closings) if opener in _CLOSING_BRACKET else len(text)
        host = _HOST_THEN_FIELD.match(text, start, end)
        if host is not None:
            end = host.end()
        elif closing < end:
            end = closing
        elif _authority_cut_short(url := text[start:end]):
            if next_space < end:
                space = _WHITESPACE.search(text, end)
                next_space = space.start() if space is not None else len(text)
            if next_at < end:
                at = text.find("@", end)
                next_at = at if at >= 0 else len(text) + 1
            if next_at < next_space:
                end = next_space
        elif _runs_past_quote(text, url, end, opener == "'"):
            if next_space < end:
                space = _WHITESPACE.search(text, end)
                next_space = space.start() if space is not None else len(text)
            end = min(next_space, closing)
        elif text.startswith('"', end):
            end -= _escaping_backslash(text, start, end)
        parts += [_redact_prose(text[position:start]), _scrub_url(text[start:end], in_text=True)]
        position = end
    parts.append(_redact_prose(text[position:]))
    return "".join(parts)


def _closing_bracket(text: str, opener: str, after: int, closings: dict[str, int]) -> int:
    if closings.get(opener, -1) < after:
        closing = _CLOSING_BRACKET[opener].search(text, after)
        closings[opener] = closing.start() if closing is not None else len(text)
    return closings[opener]


def _escaping_backslash(text: str, start: int, end: int) -> int:
    run = end
    while run > start and text[run - 1] == "\\":
        run -= 1
    return (end - run) % 2


def _authority_cut_short(url: str) -> bool:
    authority = _authority_start(url)
    if authority is None:
        return False
    start, special = authority
    if _delimiter_after(url, start, special) < len(url) or "@" in url[start:]:
        return False
    return _has_invalid_port(url[start:]) or url.endswith(":")


def _runs_past_quote(text: str, url: str, end: int, quoted: bool) -> bool:
    if not text.startswith("'", end) or _AUTHORITY_ENDED.match(url) is None:
        return False
    return _CLOSING_QUOTE_FOLLOWER.match(text, end + 1) is None or not (quoted or _in_query_or_fragment(url))


def _in_query_or_fragment(url: str) -> bool:
    authority = _AUTHORITY_ENDED.match(url)
    return authority is not None and ("?" in url[authority.end() - 1 :] or "#" in url[authority.end() - 1 :])


def _scrub_url(text: str, in_text: bool, nesting: int = 0) -> str:
    before_fragment, hash_sign, fragment = _strip_user_info(text).partition("#")
    head, separator, query = before_fragment.partition("?")
    params = separator + _redact_credential_params(query, nesting, in_text)
    if in_text and hash_sign:
        params += hash_sign + _redact_credential_params(fragment, nesting, in_text)
    return _redact_secret_shapes(_NESTED_USER_INFO.sub(r"\1", head), _BEARER_TOKEN, _url_token) + _redact_secret_shapes(
        params, _BEARER_TOKEN_IN_URL, _url_token
    )


def _redact_secret_shapes(text: str, bearer: re.Pattern[str], is_token: Callable[[str], bool]) -> str:
    if "bearer" in text.lower():
        text = bearer.sub(lambda match: REDACTED if is_token(match[1]) else match[0], text)
    return _SECRET_SHAPES.sub(REDACTED, text)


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


def _strip_user_info(text: str) -> str:
    authority = _authority_start(text)
    if authority is None:
        return text
    start, special = authority
    end = _delimiter_after(text, start, special)
    at = text.rfind("@", start, end)
    if at < 0 and _has_invalid_port(text[start:end]):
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
            if at >= 0 and (
                _PARAM_MARK.search(text, at + 1, _delimiter_after(text, at + 1, special)) is not None
                or _PATH_BEFORE_AT.match(text, end, at) is not None
            ):
                at = -1
    return text if at < 0 else text[:start] + text[at + 1 :]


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
    commas = in_text and "," in field
    joined_urls = [match.start() for match in _JOINED_URL.finditer(field)] if commas else []
    credential_ends = [match.start() for match in _CREDENTIAL_END_IN_TEXT.finditer(field)] if commas else []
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
        if _is_credential_name(name):
            parts.append(f"{name}={REDACTED}")
            value_end = _next_position(credential_ends, equals + 1)
            if value_end < 0:
                break
            parts.append(",")
            position = value_end + 1
            continue
        value_start = equals + 1
        if _ENCODED_URL.match(field, value_start):
            value_end = _next_position(credential_ends, value_start)
            encoded = field[value_start:value_end] if value_end >= 0 else field[value_start:]
            parts += [field[position:value_start], _scrub_encoded_url(encoded, nesting)]
            if value_end < 0:
                break
            parts.append(",")
            position = value_end + 1
            continue
        joined = _next_position(joined_urls, value_start)
        nested = question if _REDIRECT_VALUE.match(field, value_start) else -1
        if joined >= 0 and (nested < 0 or joined < nested):
            parts.append(field[position:joined])
            position = joined
            continue
        if nested < 0:
            parts.append(field[position:])
            break
        parts.append(field[position : nested + 1])
        position = nested + 1
    return "".join(parts)


def _next_position(positions: list[int], start: int) -> int:
    index = bisect_left(positions, start)
    return positions[index] if index < len(positions) else -1


def _is_credential_name(name: str) -> bool:
    decoded = unquote_plus(name.translate(_DROPPED_BY_PARSERS)).lower()
    return decoded in CREDENTIAL_QUERY_PARAMS or CREDENTIAL_NAME_SUFFIX.search(decoded) is not None


def _scrub_encoded_url(value: str, nesting: int) -> str:
    if nesting >= _MAX_NESTED_URLS:
        return value if _holds_no_credential(value) else REDACTED
    decoded = unquote(value)
    scrubbed = _scrub_url(decoded, in_text=True, nesting=nesting + 1)
    return value if scrubbed == decoded else quote(scrubbed, safe="[]", errors="surrogatepass")


def _holds_no_credential(value: str) -> bool:
    for _ in range(_MAX_DECODE_PASSES):
        decoded = unquote(value)
        if decoded == value:
            return scrub_log_text(value) == value
        value = decoded
    return False
