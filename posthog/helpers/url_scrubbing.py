import re
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import ParseResult, SplitResult, quote, unquote, unquote_plus, urlparse, urlsplit

REDACTED = "[REDACTED]"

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


def _body(chars: str) -> str:
    return rf"(?:[{chars}]|{_ESCAPE})"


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
_BEARER_TOKEN = re.compile(rf"(?=[Bb]){_START}(?i:bearer)(?:\s+|%20|\+)({_body('A-Za-z0-9._~+/=-')}+)")
_DIGIT = re.compile(r"[0-9]")
_TOKEN_PUNCTUATION = re.compile(r"[._~/=-]")
_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
_VALUE_IN_TEXT_STOP = re.compile(r"[,()\[\]{}]")
_AFTER_CLOSER = re.compile(r"[\s,;]")
_CLOSER = {"(": ")", "[": "]", "{": "}"}
_NO_STRUCTURE = object()
_NESTED_USER_INFO = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})[^/\\?#&\s']*@")
_ENCODED_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}%3[Aa]%2[Ff]%2[Ff]")
_WHITESPACE = re.compile(r"\s")
_CLOSING_QUOTE_FOLLOWER = re.compile(r"[\s\"<>`,;:)\]}]|\Z")
_HOST_THEN_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}[^/\\?#@:,\s]*(?=,[A-Za-z_][A-Za-z0-9_.-]*=)")
_PARAM_MARK = re.compile(r"[=&]")
_JOINED_URL = re.compile(r",(?=[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})")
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
    structured: object = _NO_STRUCTURE

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        return self.detail

    def __structlog__(self) -> object:
        return self.detail if self.structured is _NO_STRUCTURE else self.structured


def scrub_url_for_logs(value: object) -> str:
    return _scrub_url(_as_text(value), in_text=False)


def scrub_log_text(text: str) -> str:
    if not isinstance(text, str):
        return text  # type: ignore[unreachable]
    if ":/" in text or ":\\" in text:
        text = _scrub_urls_in_text(text)
    return _redact_secret_shapes(text, _looks_like_token)


def scrub_log_event(
    _logger: object, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    suffixes: dict[Any, int] = {}
    for key in list(event_dict):
        if key == "exc_info":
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
    if depth > 0 and isinstance(value, dict):
        keys = [(key, _scrub_log_value(key, 0), item) for key, item in value.items()]
        kept = {key for key, scrubbed_key, _ in keys if scrubbed_key is key or scrubbed_key == key}
        scrubbed_dict: dict[object, object] = {}
        suffixes: dict[Any, int] = {}
        for key, scrubbed_key, item in keys:
            if key not in kept:
                scrubbed_key = _unique_key(scrubbed_key, lambda name: name in scrubbed_dict or name in kept, suffixes)
            scrubbed_dict[scrubbed_key] = _scrub_log_value(item, depth - 1)
        return scrubbed_dict
    if depth > 0 and isinstance(value, list):
        return [_scrub_log_value(item, depth - 1) for item in value]
    if depth > 0 and isinstance(value, tuple):
        return tuple(_scrub_log_value(item, depth - 1) for item in value)
    try:
        shown = str(value)
        detailed = repr(value)
        structured = value.__structlog__() if hasattr(value, "__structlog__") else _NO_STRUCTURE
    except Exception:
        return value
    scrubbed = scrub_log_text(shown)
    scrubbed_detail = scrub_log_text(detailed)
    scrubbed_structured = structured if structured is _NO_STRUCTURE else _scrub_log_value(structured, depth)
    if scrubbed == shown and scrubbed_detail == detailed and scrubbed_structured == structured:
        return value
    return ScrubbedValue(scrubbed, scrubbed_detail, scrubbed_structured)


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
    while (match := _URL_START.search(text, position)) is not None:
        start = match.start()
        if next_stop < start:
            stop = _URL_STOP.search(text, match.end())
            next_stop = stop.start() if stop is not None else len(text)
        end = next_stop
        host = _HOST_THEN_FIELD.match(text, start, end)
        if host is not None and host.end() < end:
            end = host.end()
        elif _authority_cut_short(url := text[start:end]):
            if next_space < end:
                space = _WHITESPACE.search(text, end)
                next_space = space.start() if space is not None else len(text)
            if next_at < end:
                at = text.find("@", end)
                next_at = at if at >= 0 else len(text) + 1
            if next_at < next_space:
                end = next_space
        elif _runs_past_quote(text, url, end, text[start - 1 : start] == "'"):
            if next_space < end:
                space = _WHITESPACE.search(text, end)
                next_space = space.start() if space is not None else len(text)
            end = next_space
        elif text.startswith('"', end):
            end -= _escaping_backslash(text, start, end)
        closer = _CLOSER.get(text[start - 1 : start])
        parts += [text[position:start], _scrub_url(text[start:end], in_text=True, closer=closer)]
        position = end
    parts.append(text[position:])
    return "".join(parts)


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


def _scrub_url(text: str, in_text: bool, nesting: int = 0, closer: str | None = None) -> str:
    before_fragment, hash_sign, fragment = _strip_user_info(text).partition("#")
    head, separator, query = before_fragment.partition("?")
    scrubbed = (
        _NESTED_USER_INFO.sub(r"\1", head) + separator + _redact_credential_params(query, nesting, in_text, closer)
    )
    if in_text and hash_sign:
        scrubbed += hash_sign + _redact_credential_params(fragment, nesting, in_text, closer)
    return _redact_secret_shapes(scrubbed, _url_token)


def _redact_secret_shapes(text: str, is_token: Callable[[str], bool]) -> str:
    if "bearer" in text.lower():
        text = _BEARER_TOKEN.sub(lambda match: REDACTED if is_token(match[1]) else match[0], text)
    return _SECRET_SHAPES.sub(REDACTED, text)


def _url_token(token: str) -> bool:
    plain = _PERCENT_ESCAPE.sub("", token)
    return (
        _DIGIT.search(plain) is not None
        or _TOKEN_PUNCTUATION.search(plain) is not None
        or any(len(word) >= 16 for word in token.split("+"))
    )


def _looks_like_token(token: str) -> bool:
    return len(token) >= 16 and _has_digit(token)


def _has_digit(token: str) -> bool:
    return _DIGIT.search(_PERCENT_ESCAPE.sub("", token)) is not None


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
    return text if at < 0 else text[:start] + text[at + 1 :]


def _crosses_params(text: str, end: int, following: int) -> bool:
    if text.startswith(("/", "\\"), end):
        return 0 <= text.find("?", end, following)
    return _PARAM_MARK.search(text, end, following) is not None


def _redact_credential_params(params: str, nesting: int, in_text: bool, closer: str | None) -> str:
    if not params:
        return params
    params = _NESTED_USER_INFO.sub(r"\1", params)
    fields = params.split("&")
    return "&".join(
        _redact_field(field, nesting, in_text, index == len(fields) - 1, closer) for index, field in enumerate(fields)
    )


def _redact_field(field: str, nesting: int, in_text: bool, last: bool, closer: str | None) -> str:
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
            value_end = _credential_value_end(field, equals + 1, last, closer) if in_text else None
            if value_end is None:
                break
            position = value_end
            continue
        value_start = equals + 1
        if _ENCODED_URL.match(field, value_start):
            joined = _JOINED_URL.search(field, value_start) if in_text else None
            value_end = joined.start() if joined is not None else len(field)
            parts += [field[position:value_start], _scrub_encoded_url(field[value_start:value_end], nesting)]
            if joined is None:
                break
            position = value_end
            continue
        if question < 0:
            parts.append(field[position:])
            break
        parts.append(field[position : question + 1])
        position = question + 1
    return "".join(parts)


def _credential_value_end(field: str, start: int, last: bool, closer: str | None) -> int | None:
    depth = 0
    for stop in _VALUE_IN_TEXT_STOP.finditer(field, start):
        char, at = stop[0], stop.start()
        if char == ",":
            if _JOINED_URL.match(field, at):
                return at
        elif closer is None:
            continue
        elif _CLOSER.get(char) == closer:
            depth += 1
        elif char == closer:
            following = field[at + 1 : at + 2]
            separated = _AFTER_CLOSER.match(following) is not None if following else last
            if depth == 0 and separated:
                return at
            depth = max(0, depth - 1)
    return None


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
