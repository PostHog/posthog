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
    }
)

_AUTHORITY = re.compile(r"^(?P<prefix>(?:[A-Za-z][A-Za-z0-9+.-]*:)?//)(?P<authority>[^/?#]*)")

_SECRET_SHAPES = re.compile(
    r"\bph[sxarhe]_[A-Za-z0-9]+"
    r"|\bBearer(?:\s+|%20|\+)[A-Za-z0-9._~+=-]+"
    r"|\bgh[pousr]_[A-Za-z0-9]+"
    r"|\bsk-ant-[A-Za-z0-9_-]+"
    r"|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\bxox[bpa]-[A-Za-z0-9-]+"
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
