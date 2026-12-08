"""The setup around one source call in the connector gateway worker.

`source_call` rebuilds the source and its config from the request, serves the integration rows and the team
facts that Django sent, and classifies what the call raises (see `classification.py`). A handler runs one
method of the source inside the block. The process has no database, so a read that the request does not cover
fails loudly instead of returning a stale or empty answer.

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

from products.managed_warehouse.backend.facade.contracts import ManagedWarehouseTarget
from products.warehouse_sources.backend.connector_gateway.classification import Classifier, source_error
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest,
    SourceError,
    SourceErrorCode,
    TokenRefreshRequired,
)
from products.warehouse_sources.backend.connector_gateway.snapshot_backend import (
    SnapshotBackend,
    UnsupportedSnapshotOperation,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import AnySource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.gateway_context import (
    GatewayRequestContext,
    gateway_request_context,
)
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
INVALID_CONFIG_MESSAGE = "Invalid source config."
NOT_IMPLEMENTED_STATUS = 501


class SourceCallFailed(Exception):
    """A source call failed in a way that a rule of `classification.py` names."""

    def __init__(self, error: SourceError) -> None:
        super().__init__(error.code.value)
        self.error = error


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
    # The pin of the request's config, which every call passes as its `api_version`.
    api_version: str | None


def _job_inputs(request: ActionRequest) -> dict[str, Any]:
    # nosemgrep: warehouse-source-inputs-go-through-store -- the request carries the inputs, there is no `ExternalDataSource` row
    return request.config.job_inputs


@contextlib.contextmanager
def source_call(
    request: ActionRequest,
    *,
    classifier: Classifier | None = None,
    parse_config: bool = True,
    guard_custom_oauth2: bool = False,
    config_error_message: str = INVALID_CONFIG_MESSAGE,
) -> Iterator[SourceCall]:
    """Run one source call.

    `classifier` turns an exception of the call into a `SourceError`, or returns None for one that no rule names.
    `parse_config=False` is for a call that takes no config, such as the OAuth account list.
    `guard_custom_oauth2` refuses a Custom source that holds OAuth2 secrets or an integration id, for a call that
    adopts or rotates them in a database row.
    """
    source_type = request.config.source_type
    try:
        source = SourceRegistry.get_source(known_source_key(source_type))
    except ValueError as error:
        raise SourceCallFailed(
            source_error(SourceErrorCode.INVALID_INPUT, f"Unknown source type: {source_type}", error)
        ) from error
    try:
        config = source.parse_config(_job_inputs(request)) if parse_config else None
    except Exception as error:
        raise SourceCallFailed(source_error(SourceErrorCode.INVALID_INPUT, config_error_message, error)) from error

    if (
        guard_custom_oauth2
        and source.source_type == ExternalDataSourceType.CUSTOM
        and any(_job_inputs(request).get(name) for name in _CUSTOM_OAUTH2_FIELDS)
    ):
        raise SourceCallFailed(
            source_error(
                SourceErrorCode.NOT_SUPPORTED,
                CUSTOM_OAUTH2_UNSUPPORTED_MESSAGE,
                retryable=False,
                http_status=NOT_IMPLEMENTED_STATUS,
            )
        )

    with _call_scope(request, classifier, source) as team_id:
        yield SourceCall(source=source, config=config, team_id=team_id, api_version=request.config.api_version)


@contextlib.contextmanager
def destination_call(request: ActionRequest, *, classifier: Classifier | None = None) -> Iterator[int]:
    """Run one destination call. It yields the team id.

    A destination has no source class, so the config is in `request.config.job_inputs` and the caller reads it.
    The scope and the classification are the ones of `source_call`.
    """
    with _call_scope(request, classifier, None) as team_id:
        yield team_id


@contextlib.contextmanager
def _call_scope(request: ActionRequest, classifier: Classifier | None, source: AnySource | None) -> Iterator[int]:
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
            yield team_id
        except SourceCallFailed:
            raise
        except Exception as error:
            # A refresh that the call asked for wins over the exception that it raised after catching the first.
            refresh = backend.refresh_requests[0] if backend.refresh_requests else _refresh_in_chain(error)
            if refresh is not None:
                raise refresh from error
            # A call that needs a store the worker lacks is a defect, not a failure of the customer's system.
            classified = None if classifier is None or _needs_a_store(error) else classifier(error, source)
            if classified is None:
                raise
            raise SourceCallFailed(classified) from error
        # A call can swallow the refresh request and return a result built without the fresh token.
        if backend.refresh_requests:
            raise backend.refresh_requests[0]


def _refresh_in_chain(error: BaseException) -> TokenRefreshRequired | None:
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, TokenRefreshRequired):
            return current
        pending.extend((current.__cause__, current.__context__))
    return None


def _needs_a_store(error: BaseException) -> bool:
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ImproperlyConfigured | UnsupportedSnapshotOperation):
            return True
        pending.extend((current.__cause__, current.__context__))
    return False
