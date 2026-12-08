"""Classifies the failure of a source call in the worker, so that Django never matches on driver text.

Each action has the failure rules that the web views apply today:

- `validate`: any exception fails the check with one fixed message, as `_credentials_validation_failed` does.
- `discover_schemas` and the other calls that read the source: `classify_refresh_schemas_error` picks the
  message and says whether the failure is an expected one. A source with no schema discovery is unavailable.
- `list_accounts`: the failures that the account picker views turn into a 400.
- `preview_resource`: a `ValueError` is a caller mistake, as the preview view says.

A function here returns None for an exception that no rule names, so the dispatcher answers it with the
`unexpected` code. The raw text of the exception goes only in `SourceError.detail`.
"""

from collections.abc import Callable
from typing import Any

from sshtunnel import BaseSSHTunnelForwarderError

from products.warehouse_sources.backend.connector_gateway.contract import (
    AccountKind,
    ConnectorAction,
    SourceError,
    SourceErrorCode,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import (
    CDCSourceAdapter,
    CDCUnsupportedSourceTypeError,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.errors import CDCErrorCategory
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccountListingError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    HostNotAllowedError,
    TemporaryHostResolutionError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.setup_error_messages import (
    INVALID_CREDENTIALS_FALLBACK_MESSAGE,
    REFRESH_SCHEMAS_EXPECTED_ERROR_MESSAGES,
    REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE,
    UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE,
    classify_refresh_schemas_error,
    exception_text,
    source_unavailable_message,
)

type Classifier = Callable[[Exception, Any], SourceError | None]

# The views answer each of these with a 400.
CLIENT_ERROR_STATUS = 400
NOT_SUPPORTED_STATUS = 501
SERVER_ERROR_STATUS = 500

# The code for each message that `REFRESH_SCHEMAS_EXPECTED_ERROR_MESSAGES` can give. A test fails when the map
# gets a message that this table lacks.
REFRESH_SCHEMAS_MESSAGE_CODES: dict[str, SourceErrorCode] = {
    "Connection timed out while fetching schemas from the source.": SourceErrorCode.CONNECTION_TIMEOUT,
    "Could not connect to the source. Check the host, port, and network access.": SourceErrorCode.CONNECTION_FAILED,
    "Could not resolve the source host.": SourceErrorCode.HOST_RESOLUTION_FAILED,
    "Could not reach the source network.": SourceErrorCode.HOST_UNREACHABLE,
    "Could not reach the source host.": SourceErrorCode.HOST_UNREACHABLE,
    "Could not authenticate with the source. Check the connection credentials.": SourceErrorCode.INVALID_CREDENTIALS,
    "The source credentials do not have permission to fetch schemas.": SourceErrorCode.PERMISSION_DENIED,
    "SSL/TLS is required to connect to the source.": SourceErrorCode.SSL_REQUIRED,
    "Could not establish an SSH tunnel to the source.": SourceErrorCode.SSH_TUNNEL_FAILED,
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE: SourceErrorCode.HOST_NOT_ALLOWED,
    "Could not resolve the source host right now. Try again in a moment.": SourceErrorCode.TEMPORARY_HOST_RESOLUTION,
}

# A caller that tries again can pass these: the network or the resolver failed, not the customer's setup.
RETRYABLE_CODES = frozenset(
    {
        SourceErrorCode.HOST_UNREACHABLE,
        SourceErrorCode.TEMPORARY_HOST_RESOLUTION,
        SourceErrorCode.CONNECTION_TIMEOUT,
        SourceErrorCode.SSH_TUNNEL_FAILED,
        SourceErrorCode.CONNECTION_FAILED,
    }
)


def exception_type_of(error: BaseException) -> str:
    """The import path of the exception class, so that a log can tell a `ValueError` from a driver error."""
    error_class = type(error)
    return f"{error_class.__module__}.{error_class.__qualname__}"


def source_error(
    code: SourceErrorCode,
    user_message: str,
    error: Exception | None = None,
    *,
    retryable: bool | None = None,
    expected: bool = True,
    http_status: int = CLIENT_ERROR_STATUS,
) -> SourceError:
    return SourceError(
        code=code,
        user_message=user_message,
        retryable=code in RETRYABLE_CODES if retryable is None else retryable,
        http_status=http_status,
        expected=expected,
        exception_type=None if error is None else exception_type_of(error),
        detail="" if error is None else exception_text(error),
    )


def _code_of_text(error: Exception) -> SourceErrorCode:
    """The code of a failure whose message comes from the source's own map, so that the message names no code."""
    text = exception_text(error).lower()
    for pattern, message in REFRESH_SCHEMAS_EXPECTED_ERROR_MESSAGES.items():
        if pattern in text:
            return REFRESH_SCHEMAS_MESSAGE_CODES[message]
    return SourceErrorCode.SCHEMA_DISCOVERY_FAILED


def classify_validate(error: Exception, source: Any) -> SourceError:
    """`_credentials_validation_failed`: a source that raises instead of returning `(False, message)`."""
    if isinstance(error, UnicodeEncodeError):
        return source_error(
            SourceErrorCode.UNSUPPORTED_CREDENTIAL_CHARACTER,
            UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE,
            error,
            expected=False,
        )
    return source_error(
        SourceErrorCode.INVALID_CREDENTIALS, INVALID_CREDENTIALS_FALLBACK_MESSAGE, error, expected=False
    )


def make_discovery_classifier(source_type: str) -> Classifier:
    """The rules of schema discovery, which the calls that read the source also use."""

    def classify(error: Exception, source: Any) -> SourceError:
        if isinstance(error, NotImplementedError):
            return source_error(
                SourceErrorCode.SOURCE_UNAVAILABLE, source_unavailable_message(source_type), error, retryable=False
            )
        message, expected = classify_refresh_schemas_error(source.get_non_retryable_errors(), error)
        code = REFRESH_SCHEMAS_MESSAGE_CODES.get(message) or _code_of_text(error)
        if message == REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE and not expected:
            return source_error(code, message, error, retryable=True, expected=False)
        return source_error(code, message, error, retryable=code in RETRYABLE_CODES)

    return classify


def make_list_accounts_classifier(kind: AccountKind, source_type: str) -> Classifier:
    unsupported = {
        AccountKind.OAUTH: f"Source type {source_type} does not support listing OAuth accounts",
        AccountKind.CREDENTIAL: f"Source type {source_type} does not support listing accounts from credentials",
    }[kind]

    def classify(error: Exception, source: Any) -> SourceError | None:
        if isinstance(error, NotImplementedError):
            return source_error(SourceErrorCode.NOT_SUPPORTED, unsupported, error)
        if isinstance(error, IntegrationAccountListingError):
            return source_error(SourceErrorCode.ACCOUNT_LISTING_FAILED, str(error), error)
        return None

    return classify


def make_preview_classifier(source_type: str) -> Classifier:
    def classify(error: Exception, source: Any) -> SourceError | None:
        if isinstance(error, NotImplementedError):
            return source_error(
                SourceErrorCode.NOT_SUPPORTED, f"Preview is not supported for source type '{source_type}'.", error
            )
        # A manifest that fails validation, an unknown resource and a dependency cycle are all `ValueError`s
        # whose message is meant for the person who wrote the manifest.
        if isinstance(error, ValueError):
            return source_error(SourceErrorCode.INVALID_INPUT, str(error), error)
        return None

    return classify


def classify_webhook(error: Exception, source: Any) -> SourceError:
    """The webhook calls: the views show `str(error)` for a call that raises, so that text is the user message.

    The views capture every such error except a host the guard refused, and a Django view turns the message
    into its own sentence, for example "PostHog couldn't read this source's webhook to check its status".
    """
    text = str(error) or type(error).__name__
    if isinstance(error, HostNotAllowedError):
        return source_error(SourceErrorCode.HOST_NOT_ALLOWED, text, error)
    if isinstance(error, NotImplementedError):
        return source_error(
            SourceErrorCode.NOT_SUPPORTED, text, error, expected=False, http_status=NOT_SUPPORTED_STATUS
        )
    return source_error(
        SourceErrorCode.UNEXPECTED, text, error, retryable=False, expected=False, http_status=SERVER_ERROR_STATUS
    )


# Failures to reach the source database that only the customer can fix, whatever the engine. The adapter names
# the engine's own (`is_connection_error`). The CDC views answer all of them with a 400 and do not capture them.
_CDC_CONNECTION_CODES: tuple[tuple[type[BaseException], SourceErrorCode], ...] = (
    (HostNotAllowedError, SourceErrorCode.HOST_NOT_ALLOWED),
    (TemporaryHostResolutionError, SourceErrorCode.TEMPORARY_HOST_RESOLUTION),
    (BaseSSHTunnelForwarderError, SourceErrorCode.SSH_TUNNEL_FAILED),
)


def classify_cdc_unsupported(error: CDCUnsupportedSourceTypeError) -> SourceError:
    return source_error(SourceErrorCode.CDC_UNSUPPORTED_SOURCE_TYPE, str(error), error, retryable=False)


def make_cdc_classifier(adapter: CDCSourceAdapter[Any]) -> Callable[[Exception, Any], SourceError]:
    """The CDC calls: the user message is `str(error)`, which the views put after their own sentence.

    A failure to reach the database is expected. Any other error is one that the views capture.
    """

    def classify(error: Exception, source: Any) -> SourceError:
        for error_class, code in _CDC_CONNECTION_CODES:
            if isinstance(error, error_class):
                return source_error(code, str(error), error)
        if adapter.is_connection_error(error):
            info = adapter.classify_error(error)
            code = (
                SourceErrorCode.SSL_REQUIRED
                if info is not None and info.category == CDCErrorCategory.SSL_REQUIRED
                else SourceErrorCode.CONNECTION_FAILED
            )
            return source_error(code, str(error), error)
        return source_error(
            SourceErrorCode.UNEXPECTED,
            str(error) or type(error).__name__,
            error,
            retryable=False,
            expected=False,
            http_status=SERVER_ERROR_STATUS,
        )

    return classify


def make_add_table_classifier(adapter: CDCSourceAdapter[Any]) -> Classifier:
    """`add_table_failure_message`: a failure that the customer can fix has its own message, and one that is not a
    connection failure is captured."""
    classify_other = make_cdc_classifier(adapter)

    def classify(error: Exception, source: Any) -> SourceError:
        fixable = adapter.customer_fixable_error_message(error)
        if fixable:
            return source_error(SourceErrorCode.PERMISSION_DENIED, fixable, error)
        return classify_other(error, source)

    return classify


def make_classifier(action: ConnectorAction, *, source_type: str, kind: AccountKind | None = None) -> Classifier | None:
    match action:
        case ConnectorAction.SOURCE_VALIDATE:
            return classify_validate
        case (
            ConnectorAction.SOURCE_DISCOVER_SCHEMAS
            | ConnectorAction.SOURCE_DESCRIBE_SCHEMA
            | ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS
            | ConnectorAction.SOURCE_GET_CONNECTION_METADATA
        ):
            return make_discovery_classifier(source_type)
        case ConnectorAction.SOURCE_LIST_ACCOUNTS:
            return make_list_accounts_classifier(kind or AccountKind.OAUTH, source_type)
        case ConnectorAction.SOURCE_PREVIEW_RESOURCE:
            return make_preview_classifier(source_type)
        case _:
            return None


__all__ = [
    "classify_cdc_unsupported",
    "classify_webhook",
    "make_add_table_classifier",
    "make_cdc_classifier",
    "REFRESH_SCHEMAS_EXPECTED_ERROR_MESSAGES",
    "REFRESH_SCHEMAS_MESSAGE_CODES",
    "classify_validate",
    "make_classifier",
    "make_discovery_classifier",
    "make_list_accounts_classifier",
    "make_preview_classifier",
    "source_error",
]
