"""The setup around one source call in the connector gateway worker, and the mapping of its errors.

`source_call` rebuilds the source and its config from the request, serves the integration rows and the team
facts that Django sent, and turns any exception into a `SourceCallFailed`. A handler then runs one method of
the source inside the block. The process has no database, so a read that the request does not cover fails
loudly instead of returning a stale or empty answer.

A handler never logs the request, the config or the result, because they hold credentials and customer data.
"""

import threading
import contextlib
from collections.abc import Iterator
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from posthog.dataclasses import frozen
from posthog.integrations.backend import use_backend
from posthog.integrations.backend.protocol import RowScope, TokenRefresh
from posthog.temporal.common.errors import NonReportableError

from products.managed_warehouse.backend.facade.contracts import ManagedWarehouseTarget
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest,
    GatewayErrorKind,
    TokenRefreshRequired,
)
from products.warehouse_sources.backend.connector_gateway.snapshot_backend import (
    SnapshotBackend,
    UnsupportedSnapshotOperation,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    AnySource,
    error_message_matches,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.gateway_context import (
    GatewayRequestContext,
    gateway_request_context,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import HostNotAllowedError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import (
    SourceRegistry,
    known_source_key,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType

# The Custom source adopts and rotates OAuth2 secrets in a database row, which the worker cannot reach.
_CUSTOM_OAUTH2_FIELDS = ("auth_oauth2_integration_id", "auth_oauth2_client_secret", "auth_oauth2_refresh_token")
CUSTOM_OAUTH2_UNSUPPORTED_MESSAGE = (
    "A Custom source with OAuth2 credentials needs the database, so the connector gateway cannot run this call yet"
)
DATABASE_ACCESS_MESSAGE = "The connector gateway has no database, and this call tried to use it"


class SourceCallFailed(Exception):
    """A source call failed. `ActionFailed` in the worker carries the same fields into the error response."""

    def __init__(
        self,
        message: str,
        *,
        kind: GatewayErrorKind,
        expected: bool,
        exception_type: str | None,
        enum_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.expected = expected
        self.exception_type = exception_type
        self.enum_code = enum_code


# `use_backend` and the gateway context are process globals, so two calls in one process would overwrite each
# other's rows and team facts. The worker runs each call in its own process, which makes this lock free there. The
# inline dispatcher runs several calls in one process, and the lock serializes them.
_CALL_LOCK = threading.Lock()


class _RecordingBackend(SnapshotBackend):
    """Remembers each refresh that the source asked for, because a source can catch the exception and go on."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refresh_requests: list[TokenRefreshRequired] = []

    def refresh_access_token(
        self, scope: RowScope, *, team_id: int, id: int, stale_access_token: str | None
    ) -> TokenRefresh:
        try:
            return super().refresh_access_token(scope, team_id=team_id, id=id, stale_access_token=stale_access_token)
        except TokenRefreshRequired as refresh:
            self.refresh_requests.append(refresh)
            raise


@frozen
class SourceCall:
    source: AnySource
    config: Any
    team_id: int
    # The pin of the request's config, for a call that gets no `api_version` argument.
    api_version: str | None


def _job_inputs(request: ActionRequest) -> dict[str, Any]:
    # nosemgrep: warehouse-source-inputs-go-through-store -- the request carries the inputs, there is no `ExternalDataSource` row
    return request.config.job_inputs


def exception_type_of(error: BaseException) -> str:
    """The import path of the exception class, so that the web process can tell a `ValueError` from a driver error."""
    error_class = type(error)
    return f"{error_class.__module__}.{error_class.__qualname__}"


@contextlib.contextmanager
def source_call(
    request: ActionRequest, *, parse_config: bool = True, guard_custom_oauth2: bool = False
) -> Iterator[SourceCall]:
    """Run one source call. `parse_config=False` is for a call that takes no config, such as the OAuth account list.

    `guard_custom_oauth2` refuses a Custom source that holds OAuth2 secrets or an integration id, for a call that
    adopts or rotates them in a database row.
    """
    try:
        source = SourceRegistry.get_source(known_source_key(request.config.source_type))
        config = source.parse_config(_job_inputs(request)) if parse_config else None
    except Exception as error:
        raise SourceCallFailed(
            str(error) or type(error).__name__,
            kind=GatewayErrorKind.BAD_REQUEST,
            expected=True,
            exception_type=exception_type_of(error),
        ) from error

    if (
        guard_custom_oauth2
        and source.source_type == ExternalDataSourceType.CUSTOM
        and any(_job_inputs(request).get(name) for name in _CUSTOM_OAUTH2_FIELDS)
    ):
        raise SourceCallFailed(
            CUSTOM_OAUTH2_UNSUPPORTED_MESSAGE,
            kind=GatewayErrorKind.BAD_REQUEST,
            expected=True,
            exception_type=None,
        )

    team_id = request.team.team_id
    endpoint = request.team.managed_warehouse_target
    context = GatewayRequestContext(
        team_id=team_id,
        organization_id=request.team.organization_id,
        managed_warehouse_target=(
            None if endpoint is None else ManagedWarehouseTarget(host=endpoint.host, ports=frozenset(endpoint.ports))
        ),
        managed_warehouse_ingress_ips=() if endpoint is None else tuple(endpoint.ingress_ips),
    )
    backend = _RecordingBackend(team_id=team_id, snapshots=request.config.integrations)
    with _CALL_LOCK, use_backend(backend), gateway_request_context(context):
        try:
            yield SourceCall(source=source, config=config, team_id=team_id, api_version=request.config.api_version)
        except SourceCallFailed:
            raise
        except Exception as error:
            # A refresh that the source asked for wins over the exception that it raised after catching the first.
            if backend.refresh_requests:
                raise _refresh_failure(backend.refresh_requests[0]) from error
            raise classify_error(error, source) from error
        # A source can swallow the refresh request and return a result built without the fresh token.
        if backend.refresh_requests:
            raise _refresh_failure(backend.refresh_requests[0])


def _refresh_failure(refresh: TokenRefreshRequired) -> SourceCallFailed:
    return SourceCallFailed(
        str(refresh),
        kind=GatewayErrorKind.TOKEN_REFRESH_REQUIRED,
        expected=True,
        exception_type=exception_type_of(refresh),
    )


def classify_error(error: Exception, source: AnySource) -> SourceCallFailed:
    chain = list(_exception_chain(error))

    refresh = next((item for item in chain if isinstance(item, TokenRefreshRequired)), None)
    if refresh is not None:
        return _refresh_failure(refresh)

    rejected_host = next((item for item in chain if isinstance(item, HostNotAllowedError)), None)
    if rejected_host is not None:
        return SourceCallFailed(
            str(rejected_host),
            kind=GatewayErrorKind.HOST_NOT_ALLOWED,
            expected=True,
            exception_type=exception_type_of(rejected_host),
        )

    # The sources keep a missing row, a missing cache and a missing queue as separate failures, but every one of
    # them is a call that needs a store the worker lacks.
    database_use = next(
        (item for item in chain if isinstance(item, ImproperlyConfigured | UnsupportedSnapshotOperation)), None
    )
    if database_use is not None:
        return SourceCallFailed(
            f"{DATABASE_ACCESS_MESSAGE}: {database_use}",
            kind=GatewayErrorKind.INTERNAL,
            expected=False,
            exception_type=exception_type_of(database_use),
        )

    message = str(error) or type(error).__name__
    return SourceCallFailed(
        message,
        kind=GatewayErrorKind.SOURCE_ERROR,
        expected=isinstance(error, NonReportableError)
        or error_message_matches(message, _non_retryable_patterns(source)),
        exception_type=exception_type_of(error),
    )


def _non_retryable_patterns(source: AnySource) -> list[str]:
    try:
        return list(source.get_non_retryable_errors())
    except Exception:
        return []


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend((current.__cause__, current.__context__))
