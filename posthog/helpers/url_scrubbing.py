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

_AUTHORITY = re.compile(r"^(?P<prefix>[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.-]*:)?//)(?P<authority>[^/?#]*)")

_START = r"(?:(?<=%[0-9A-Fa-f]{2})|\b)"
_UNDERSCORE = r"(?:_|%5[Ff])"
_HYPHEN = r"(?:-|%2[Dd])"
_TOKEN_CHAR = r"(?:[A-Za-z0-9._~+=-]|%[0-9A-Fa-f]{2})"

_SECRET_SHAPES = re.compile(
    rf"{_START}ph[sxarhe]{_UNDERSCORE}[A-Za-z0-9]+"
    rf"|{_START}(?i:bearer)(?:\s+|%20|\+){_TOKEN_CHAR}+"
    rf"|{_START}gh[pousr]{_UNDERSCORE}[A-Za-z0-9]+"
    rf"|{_START}github{_UNDERSCORE}pat{_UNDERSCORE}[A-Za-z0-9_]+"
    rf"|{_START}sk{_HYPHEN}ant{_HYPHEN}[A-Za-z0-9_-]+"
    rf"|{_START}sk{_HYPHEN}[A-Za-z0-9_-]{{16,}}"
    rf"|{_START}xox[bpa]{_HYPHEN}[A-Za-z0-9-]+"
)


def scrub_url_for_logs(value: object) -> str:
    text = _as_text(value)
    without_fragment = text.split("#", 1)[0]
    head, separator, query = without_fragment.partition("?")
    scrubbed = _strip_user_info(head) + separator + _redact_credential_params(query)
    return _SECRET_SHAPES.sub(REDACTED, scrubbed)


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        return ""


def _strip_user_info(head: str) -> str:
    match = _AUTHORITY.match(head)
    if match is None or "@" not in match["authority"]:
        return head
    host = match["authority"].rsplit("@", 1)[1]
    return match["prefix"] + host + head[match.end() :]


def _redact_credential_params(query: str) -> str:
    return "&".join(_redact_param(param) for param in query.split("&")) if query else query


def _redact_param(param: str) -> str:
    name, equals, _ = param.partition("=")
    if equals and unquote_plus(name).lower() in CREDENTIAL_QUERY_PARAMS:
        return f"{name}={REDACTED}"
    return param
