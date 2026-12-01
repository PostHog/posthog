import re
from urllib.parse import unquote_plus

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
    rf"{_START}ph[sxarhe]{_UNDERSCORE}{_body('A-Za-z0-9')}+"
    rf"|{_START}(?i:bearer)(?:\s+|%20|\+){_body('A-Za-z0-9._~+/=-')}+"
    rf"|{_START}gh[pousr]{_UNDERSCORE}{_body('A-Za-z0-9')}+"
    rf"|{_START}github{_UNDERSCORE}pat{_UNDERSCORE}{_body('A-Za-z0-9_')}+"
    rf"|{_START}sk{_HYPHEN}ant{_HYPHEN}{_body('A-Za-z0-9_-')}+"
    rf"|{_START}sk{_HYPHEN}{_body('A-Za-z0-9_-')}{{16,}}"
    rf"|{_START}xox[bpa]{_HYPHEN}{_body('A-Za-z0-9-')}+"
)


def scrub_url_for_logs(value: object) -> str:
    text = _strip_user_info(_as_text(value))
    without_fragment = text.split("#", 1)[0]
    head, separator, query = without_fragment.partition("?")
    return _SECRET_SHAPES.sub(REDACTED, head + separator + _redact_credential_params(query))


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


def _redact_credential_params(query: str) -> str:
    return "&".join(_redact_param(param) for param in query.split("&")) if query else query


def _redact_param(param: str) -> str:
    name, equals, _ = param.partition("=")
    if not equals:
        return param
    decoded = unquote_plus(name.translate(_DROPPED_BY_PARSERS)).lower()
    if decoded in CREDENTIAL_QUERY_PARAMS or CREDENTIAL_NAME_SUFFIX.search(decoded):
        return f"{name}={REDACTED}"
    return param
