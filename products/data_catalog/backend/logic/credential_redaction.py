"""Replace credentials in a known format before a query reaches the model or the suggestion store.

This is a basic safeguard and not a guarantee. SQL has no reliable sign that a value is a secret, so an ordinary
password stays. The formats follow the Signals product's list, which its facade does not expose.
"""

import re

from posthog.models.utils import (
    HEATMAP_SCREENSHOT_SECRET_PREFIX,
    OAUTH_ACCESS_TOKEN_PREFIX,
    OAUTH_REFRESH_TOKEN_PREFIX,
    PERSONAL_API_KEY_PREFIX,
    SECRET_API_TOKEN_PREFIX,
)

REDACTED = "[redacted]"

# Project API tokens (`phc_`) are public by design and stay out of this list.
_POSTHOG_SECRET_PREFIXES = (
    PERSONAL_API_KEY_PREFIX,
    SECRET_API_TOKEN_PREFIX,
    HEATMAP_SCREENSHOT_SECRET_PREFIX,
    OAUTH_ACCESS_TOKEN_PREFIX,
    OAUTH_REFRESH_TOKEN_PREFIX,
)

# A key can sit next to an underscore, as in `my_phx_...` or `phx_..._prod`, so these bounds take an underscore as a
# separator, which `\b` does not. HogQL reads `\n` and the other escapes in a string as control characters, so a key
# can also start right after one.
_ESCAPE_BEFORE = r"(?<=\\[nrtbfv0])"
_START = r"(?:(?<![A-Za-z0-9])|" + _ESCAPE_BEFORE + ")"
_END = r"(?![A-Za-z0-9])"
_POSTHOG_SECRET = (
    _START + "(?:" + "|".join(re.escape(prefix) for prefix in _POSTHOG_SECRET_PREFIXES) + ")[A-Za-z0-9]{16,}" + _END
)
# An AI gateway token holds URL-safe characters after its prefix.
_AI_GATEWAY_TOKEN = _START + r"phe_[A-Za-z0-9_-]{16,}"
# An MCP gateway agent token is a Django signed value: base64 parts with `.` and `:` between them.
_MCP_GATEWAY_TOKEN = _START + r"mcp_gw_[A-Za-z0-9_.:-]{16,}"
# A GitHub installation token can hold a JWT, so its pattern takes dots and dashes too.
_GITHUB_INSTALLATION_TOKEN = _START + r"ghs_[A-Za-z0-9._-]{20,}"
_GITHUB_TOKEN = _START + r"gh[pour]_[A-Za-z0-9]{20,}" + _END
_GITHUB_FINE_GRAINED_TOKEN = _START + r"github_pat_[A-Za-z0-9_]{20,}"
_GITLAB_TOKEN = _START + r"glpat-[A-Za-z0-9_-]{20,}"
_GOOGLE_API_KEY = _START + r"AIza[A-Za-z0-9_-]{35}(?![\w-])"
_AWS_ACCESS_KEY_ID = _START + r"(?:AKIA|ASIA)[A-Z0-9]{16}" + _END
_SLACK_TOKEN = _START + r"(?:xox[abeoprs]|xapp)-[A-Za-z0-9-]{10,}"
# The mode is part of the prefix, because `sk_` also starts the name of a surrogate key column.
_STRIPE_KEY = _START + r"[sr]k_(?:live|test)_[A-Za-z0-9]{10,}" + _END
_OPENAI_KEY = _START + r"sk-[A-Za-z0-9_-]{20,}"
# A webhook signing secret, such as the ones that account audits issue, holds Base64 after its prefix.
_WEBHOOK_SIGNING_SECRET = _START + r"whsec_[A-Za-z0-9+/_-]{20,}={0,2}"
# An incoming webhook URL holds its secret in the path, so anyone with the URL can post.
_SLACK_WEBHOOK = r"hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]+"
_DISCORD_WEBHOOK = r"discord(?:app)?\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+"
# A private key, up to the end of the string literal that holds it.
_PRIVATE_KEY = r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[^'\"]*"
# The header of a JWT is JSON that starts with `{"`, but its claims can start with white space. The lookbehind starts
# one scan for each run of token characters, so a long run stays cheap.
_JWT = r"(?:(?<![\w-])|" + _ESCAPE_BEFORE + r")eyJ[\w-]+\.[\w-]+\.[\w-]*"
# A legacy personal API key is a bare `secrets.token_urlsafe(32)`, 43 URL-safe characters with no prefix, as
# `looks_like_legacy_personal_api_key` reads it. A random key of that length holds a digit and letters of both cases,
# and a column name of the same length rarely does.
_LEGACY_PERSONAL_API_KEY = (
    r"(?:(?<![A-Za-z0-9_-])|"
    + _ESCAPE_BEFORE
    + r")(?=[A-Za-z0-9_-]{0,42}[0-9])(?=[A-Za-z0-9_-]{0,42}[A-Z])(?=[A-Za-z0-9_-]{0,42}[a-z])[A-Za-z0-9_-]{43}"
    + r"(?![A-Za-z0-9_-])"
)

_CREDENTIAL = re.compile(
    "|".join(
        (
            _POSTHOG_SECRET,
            _AI_GATEWAY_TOKEN,
            _MCP_GATEWAY_TOKEN,
            _GITHUB_INSTALLATION_TOKEN,
            _GITHUB_TOKEN,
            _GITHUB_FINE_GRAINED_TOKEN,
            _GITLAB_TOKEN,
            _GOOGLE_API_KEY,
            _AWS_ACCESS_KEY_ID,
            _SLACK_TOKEN,
            _STRIPE_KEY,
            _OPENAI_KEY,
            _WEBHOOK_SIGNING_SECRET,
            _SLACK_WEBHOOK,
            _DISCORD_WEBHOOK,
            _PRIVATE_KEY,
            _JWT,
            _LEGACY_PERSONAL_API_KEY,
        )
    )
)
# The password in a URL, such as `https://user:password@example.com/` or `redis://:password@example.com/`.
# A query can hold the URL in a string literal or in a comment, so a quote does not end the user or the password. The
# password runs to the last `@` before a white space or a `?`, as RFC 3986 reads the user part up to the last `@`, so
# it can hold `@`, `/` and `#`. A `?` ends it, because `?` starts the query part of a URL that has a port, as in
# `https://example.com:443?to=ann@example.com`. The scan starts again at each `://`, so the user
# and the password have a length limit, and a long text with many `://` and no `@` stays fast.
_URL_PASSWORD = re.compile(r"(://(?:[^/\s:@?#\\]|\\.){0,256}:)(?:[^\s?\\]|\\.){1,256}(?=@)")


def redact_credentials(text: str) -> str:
    return _URL_PASSWORD.sub(rf"\1{REDACTED}", _CREDENTIAL.sub(REDACTED, text))


def holds_credential(text: str) -> bool:
    """Whether the text holds a credential in a known format, or the marker of one."""
    return REDACTED in redact_credentials(text)
