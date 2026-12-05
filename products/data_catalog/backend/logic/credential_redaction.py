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

_CREDENTIAL = re.compile(
    "|".join(
        (
            r"\b(?:" + "|".join(re.escape(prefix) for prefix in _POSTHOG_SECRET_PREFIXES) + r")[A-Za-z0-9]{16,}\b",
            # A GitHub installation token can hold a JWT, so its pattern takes dots and dashes too.
            r"\bghs_[A-Za-z0-9._-]{20,}",
            r"\bgh[pour]_[A-Za-z0-9]{20,}\b",
            r"\bgithub_pat_[A-Za-z0-9_]{20,}\b",
            r"\bglpat-[A-Za-z0-9_-]{20,}",
            # Google.
            r"\bAIza[A-Za-z0-9_-]{35}(?![\w-])",
            r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
            r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}",
            # Stripe. The mode is part of the prefix, because `sk_` also starts the name of a surrogate key column.
            r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{10,}\b",
            # OpenAI, and the services that copy its format.
            r"\bsk-[A-Za-z0-9_-]{20,}",
            # A private key, up to the end of the string literal that holds it.
            r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[^'\"]*",
            # A JWT. The lookbehind starts one scan for each run of token characters, so a long run stays cheap.
            r"(?<![\w-])eyJ[\w-]+\.eyJ[\w-]+\.[\w-]*",
        )
    )
)
# The password in a URL, such as `https://user:password@example.com/` or `redis://:password@example.com/`.
_URL_PASSWORD = re.compile(r"(://[^/\s:@'\"?#]*:)[^/\s'\"?#]+(?=@)")


def redact_credentials(text: str) -> str:
    return _URL_PASSWORD.sub(rf"\1{REDACTED}", _CREDENTIAL.sub(REDACTED, text))


def holds_credential(text: str) -> bool:
    """Whether the text holds a credential in a known format, or the marker of one."""
    return REDACTED in redact_credentials(text)
