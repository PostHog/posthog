"""What the source setup endpoints tell a person when a call to their source fails.

The web views and the connector gateway worker both read these, so a call that runs in the worker fails
with the text that the same call in the web process shows.
"""

from collections.abc import Mapping

from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
)

REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE = "Could not fetch schemas from source."

INVALID_CREDENTIALS_FALLBACK_MESSAGE = (
    "We couldn't validate those credentials. Check they're correct and have the required access, then try again."
)

UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE = (
    "One of the values you entered contains an unsupported character, such as a curly quote. "
    "Copy the value again from your provider and paste only the value."
)

REFRESH_SCHEMAS_EXPECTED_ERROR_MESSAGES = {
    "timeout": "Connection timed out while fetching schemas from the source.",
    "timed out": "Connection timed out while fetching schemas from the source.",
    "connection refused": "Could not connect to the source. Check the host, port, and network access.",
    "could not connect": "Could not connect to the source. Check the host, port, and network access.",
    "could not translate host name": "Could not resolve the source host.",
    "name or service not known": "Could not resolve the source host.",
    "network is unreachable": "Could not reach the source network.",
    "no route to host": "Could not reach the source host.",
    "access denied": "Could not authenticate with the source. Check the connection credentials.",
    "authentication failed": "Could not authenticate with the source. Check the connection credentials.",
    "password authentication failed": "Could not authenticate with the source. Check the connection credentials.",
    "unauthorized": "Could not authenticate with the source. Check the connection credentials.",
    "forbidden": "The source credentials do not have permission to fetch schemas.",
    "ssl/tls connection is required": "SSL/TLS is required to connect to the source.",
    "could not establish session to ssh gateway": "Could not establish an SSH tunnel to the source.",
    # Raised by the connect-time host check of every SQL source; the map is matched on lowercased text.
    "database host not allowed": DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    "temporary failure resolving": "Could not resolve the source host right now. Try again in a moment.",
}


def source_unavailable_message(source_type: str) -> str:
    # A source with no schema discovery is an unreleased scaffold the UI normally hides. Tell the
    # user it isn't ready rather than exposing the internal "schema discovery" wording.
    return (
        f"The {source_type} source isn't available to connect yet. "
        "Choose a different source, or contact support if you were expecting it."
    )


def exception_text(error: Exception) -> str:
    message = " ".join(str(arg) for arg in error.args if arg is not None) or str(error)
    return f"{type(error).__name__}: {message}"


def classify_refresh_schemas_error(
    non_retryable_errors: Mapping[str, str | None], error: Exception
) -> tuple[str, bool]:
    """The message to show for a failed call to a source, and whether the failure is an expected one.

    `non_retryable_errors` is `get_non_retryable_errors()` of the source, or empty without a source.
    """
    error_text = exception_text(error)
    normalized_error_text = error_text.lower()
    matched_source_error = False

    for pattern, friendly_message in non_retryable_errors.items():
        if pattern and pattern.lower() in normalized_error_text:
            if friendly_message:
                return friendly_message, True
            matched_source_error = True

    for pattern, friendly_message in REFRESH_SCHEMAS_EXPECTED_ERROR_MESSAGES.items():
        if pattern in normalized_error_text:
            return friendly_message, True

    if matched_source_error:
        return REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE, True

    return REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE, False
