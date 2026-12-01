import re
from collections.abc import Callable, MutableMapping
from typing import Any
from urllib.parse import ParseResult, SplitResult, unquote_plus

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


def _body(chars: str) -> str:
    return rf"(?:[{chars}]|%[0-9A-Fa-f]{{2}})"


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
_NESTED_USER_INFO = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2})[^/\\?#@&\s]*@")
_PARAM_SEPARATOR = re.compile(r"([&?])")
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_JSON_SCALARS = (bool, int, float, type(None))
_URL_IN_TEXT = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{0,31}:[/\\]{2}[^\s'\"<>`]+")


def scrub_url_for_logs(value: object) -> str:
    return _scrub_url(_as_text(value), in_text=False)


def scrub_log_text(text: str) -> str:
    if not isinstance(text, str):
        return text  # type: ignore[unreachable]
    if ":/" in text or ":\\" in text:
        text = _URL_IN_TEXT.sub(lambda url: _scrub_url(url[0], in_text=True), text)
    return _redact_secret_shapes(text, _looks_like_token)


def scrub_log_event(
    _logger: object, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    for key, value in event_dict.items():
        if key != "exc_info":
            event_dict[key] = _scrub_log_value(value, depth=2)
    return event_dict


def scrub_rendered_log(_logger: object, _method_name: str, rendered: Any) -> Any:
    if not isinstance(rendered, str) or "\x1b" not in rendered:
        return scrub_log_text(rendered)
    return "".join(_scrub_colored_line(line) for line in rendered.splitlines(keepends=True))


def _scrub_colored_line(line: str) -> str:
    # Highlighters color a URL's parts separately, so scrub the line without its escape codes.
    plain = _ANSI_ESCAPE.sub("", line)
    scrubbed = scrub_log_text(plain)
    return line if scrubbed == plain else scrubbed


def _scrub_log_value(value: object, depth: int) -> object:
    if isinstance(value, str):
        return scrub_log_text(value)
    if isinstance(value, _JSON_SCALARS):
        return value
    if isinstance(value, ParseResult | SplitResult):
        return scrub_log_text(value.geturl())
    if depth > 0 and isinstance(value, dict):
        return {_scrub_log_value(key, 0): _scrub_log_value(item, depth - 1) for key, item in value.items()}
    if depth > 0 and isinstance(value, list):
        return [_scrub_log_value(item, depth - 1) for item in value]
    if depth > 0 and isinstance(value, tuple):
        return tuple(_scrub_log_value(item, depth - 1) for item in value)
    try:
        text = repr(value)
    except Exception:
        return value
    scrubbed = scrub_log_text(text)
    return value if scrubbed == text else scrubbed


def _scrub_url(text: str, in_text: bool) -> str:
    before_fragment, hash_sign, fragment = _strip_user_info(text).partition("#")
    head, separator, query = before_fragment.partition("?")
    scrubbed = head + separator + _redact_credential_params(query)
    if in_text and hash_sign:
        scrubbed += hash_sign + _redact_credential_params(fragment)
    return _redact_secret_shapes(scrubbed, _any_token)


def _redact_secret_shapes(text: str, is_token: Callable[[str], bool]) -> str:
    # Bearer goes first, so a key shape inside a bearer token cannot end the match early.
    if "bearer" in text.lower():
        text = _BEARER_TOKEN.sub(lambda match: REDACTED if is_token(match[1]) else match[0], text)
    return _SECRET_SHAPES.sub(REDACTED, text)


def _any_token(_token: str) -> bool:
    return True


def _looks_like_token(token: str) -> bool:
    return len(token) >= 16 and _DIGIT.search(token) is not None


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
        if following >= 0 and (fragment < 0 or following < fragment):
            at = text.rfind("@", start, _delimiter_after(text, following, special))
    return text if at < 0 else text[:start] + text[at + 1 :]


def _redact_credential_params(params: str) -> str:
    if not params:
        return params
    params = _NESTED_USER_INFO.sub(r"\1", params)
    return "".join(_redact_param(part) for part in _PARAM_SEPARATOR.split(params))


def _redact_param(param: str) -> str:
    name, equals, _ = param.partition("=")
    if not equals:
        return param
    decoded = unquote_plus(name.translate(_DROPPED_BY_PARSERS)).lower()
    if decoded in CREDENTIAL_QUERY_PARAMS or CREDENTIAL_NAME_SUFFIX.search(decoded):
        return f"{name}={REDACTED}"
    return param
