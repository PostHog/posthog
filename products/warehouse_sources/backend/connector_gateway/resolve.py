"""Resolve the config of a connector call in Django, so the connector gateway service needs no database access.

Django reads the source's job inputs and every integration row that the inputs point at, refreshes an
OAuth token that would expire before the call can end, and sends the values with the call. The service
installs the snapshots with `SnapshotBackend`. When a connector in the service still needs a new token,
the service answers with a `TokenRefreshError`, and Django calls `refresh_integrations`. Django sends the
call again one time only when `is_idempotent_call` allows it, because the connector can have sent a write
before it asked for the token.
"""

import copy
from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import Any

from pydantic import ValidationError

from posthog.cloud_utils import is_cloud
from posthog.integrations import AuthType, IntegrationManager, IntegrationRecord, UndecryptedIntegrationSecretError
from posthog.models.integration import InstagramIntegration, MetaAdsIntegration, MetaGraphIntegration
from posthog.models.integration.oauth import OauthIntegration
from posthog.models.team import Team
from posthog.utils import get_instance_region

from products.managed_warehouse.backend.facade import api as managed_warehouse
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ConnectorAction,
    IntegrationSnapshot,
    ManagedWarehouseEndpoint,
    ResolvedConfig,
    TeamContext,
)
from products.warehouse_sources.backend.connector_gateway.contract.messages import contract_error
from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.presentation.views.external_data_source.helpers import (
    get_oauth_integration_kinds,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import AnySource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.oauth_pointers import (
    OAuthPointerShapeError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry

# Time for the request to reach the service and for the connector to start, added to the timeout of the action.
REFRESH_MARGIN_SECONDS = 60

# Meta issues no refresh token. These kinds swap the access token in its last week through their own adapter,
# which writes the row, so the swap must run in Django.
_META_GRAPH_ADAPTERS: Mapping[str, type[MetaGraphIntegration]] = {
    adapter.kind: adapter for adapter in (MetaAdsIntegration, InstagramIntegration)
}


def build_team_context(team: Team, *, source_type: str | None = None) -> TeamContext:
    """The team facts that the service needs. Without `source_type` the managed warehouse target is None."""
    organization_id = str(team.organization_id)
    return TeamContext(
        team_id=team.id,
        organization_id=organization_id,
        # Self-hosted and local deployments have no region.
        region=get_instance_region() or "",
        managed_warehouse_target=_managed_warehouse_endpoint(organization_id, source_type),
    )


def resolve_config(
    team: Team,
    source_type: str,
    job_inputs: Mapping[str, Any],
    *,
    action: ConnectorAction,
    api_version: str | None = None,
    integration_ids: Collection[int] = (),
) -> ResolvedConfig:
    """The job inputs and a snapshot of the integration row that their OAuth pointer in use names.

    `integration_ids` names more rows that the action args hold, such as the connection of a
    `source.list_accounts` call, which has no job inputs yet. Only rows of this team and of a kind that
    an OAuth field of the source declares get a snapshot. A pointer under an option that is not selected
    gets none, because the connector never reads it.

    A pointer to a row that does not exist gets no snapshot, so the connector raises its usual error
    when it reads the row. A token refresh that fails does not raise: the snapshot holds the old token
    and the error of the row, as the row does after a failed refresh in Django.
    """
    source = SourceRegistry.get_source(source_type)
    ids = _pointed_integration_ids(source, job_inputs)
    ids += [id for id in dict.fromkeys(integration_ids) if id not in ids]
    kinds = get_oauth_integration_kinds(source.get_source_config.fields)
    records = IntegrationManager.kinds(*kinds, auth_types="any").get_many(team.id, ids) if ids and kinds else {}
    # Django may send any deadline up to the hard cap of the action, so the token must outlive that cap.
    expires_within_seconds = ACTIONS[action].max_timeout_seconds + REFRESH_MARGIN_SECONDS
    records = {id: _refreshed_if_expiring(record, expires_within_seconds) for id, record in records.items()}
    try:
        return ResolvedConfig(
            source_type=str(source_type),
            job_inputs=copy.deepcopy(dict(job_inputs)),
            integrations=[_snapshot(records[id]) for id in ids if id in records],
            api_version=api_version,
        )
    except ValidationError as error:
        # The text of a raw error can repeat a secret value of the inputs.
        raise contract_error(error, "config") from None


def resolve_source_config(source: ExternalDataSource, *, action: ConnectorAction) -> ResolvedConfig:
    """`resolve_config` for a stored source."""
    return resolve_config(
        source.team,
        source.source_type,
        SourceInputsStore.load(source),
        action=action,
        api_version=source.api_version,
    )


def refresh_integrations(
    team_id: int, config: ResolvedConfig, *, integration_ids: Collection[int] | None = None
) -> ResolvedConfig:
    """`config` with new OAuth tokens, after the service answered with a `TokenRefreshError`.

    Refreshes the rows in `integration_ids`, or every OAuth row of `config` when it is None. A row
    refreshes only while it still stores the token that the service held, so a row that another
    worker refreshed in the meantime comes back with that worker's token and no second refresh.
    A snapshot of a row that is not in `team_id` is dropped, so a config cannot carry rows into
    the call of another team.
    """
    records = IntegrationManager.any.get_many(team_id, [snapshot.id for snapshot in config.integrations])
    snapshots: list[IntegrationSnapshot] = []
    for snapshot in config.integrations:
        record = records.get(snapshot.id)
        if record is None:
            # The row was deleted after the first call. The connector raises its usual error without it.
            continue
        if not _can_refresh(record) or (integration_ids is not None and snapshot.id not in integration_ids):
            snapshots.append(snapshot)
            continue
        if _stored_access_token(record) == (snapshot.sensitive_config.get("access_token") or ""):
            record = OauthIntegration(record).refresh_access_token()
        snapshots.append(_snapshot(record))
    return config.model_copy(update={"integrations": snapshots})


def _managed_warehouse_endpoint(organization_id: str, source_type: str | None) -> ManagedWarehouseEndpoint | None:
    # The host guard skips every address check outside cloud, so no target is needed there.
    if source_type is None or not is_cloud():
        return None
    target = managed_warehouse.get_managed_warehouse_target(organization_id, source_type=str(source_type))
    if target is None:
        return None
    return ManagedWarehouseEndpoint(
        host=target.host,
        ports=sorted(target.ports),
        ingress_ips=list(managed_warehouse.managed_warehouse_ingress_ips()),
    )


def _pointed_integration_ids(source: AnySource, job_inputs: Mapping[str, Any]) -> list[int]:
    try:
        pointer = source.in_use_oauth_pointer(job_inputs)
    except OAuthPointerShapeError:
        # The inputs cannot tell which pointer is in use, so no row gets a snapshot.
        return []
    return [] if pointer is None else [pointer.integration_id]


def _can_refresh(record: IntegrationRecord) -> bool:
    # A terminal grant cannot refresh, so a refresh only calls the provider to fail again.
    return (
        record.auth_type == AuthType.OAUTH
        and record.kind in OauthIntegration.supported_kinds
        and record.kind not in _META_GRAPH_ADAPTERS
        and not record.config.get("refresh_terminal")
    )


def _refreshed_if_expiring(record: IntegrationRecord, expires_within_seconds: float) -> IntegrationRecord:
    meta_adapter = _META_GRAPH_ADAPTERS.get(record.kind)
    if meta_adapter is not None and record.auth_type == AuthType.OAUTH:
        # The adapter swaps the token only in its last week, so the connector finds no swap to do.
        adapter = meta_adapter(record)
        adapter.refresh_access_token()
        return adapter.integration
    if not _can_refresh(record):
        return record
    oauth = OauthIntegration(record)
    # Connectors refresh a token at half of its lifetime (`access_token_expired()` with no threshold),
    # and the service cannot refresh. So refresh when that point has passed, or when the token ends
    # before the call can end.
    if oauth.access_token_expired() or oauth.access_token_expired(
        time_threshold=timedelta(seconds=expires_within_seconds)
    ):
        return oauth.refresh_access_token()
    return record


def _stored_access_token(record: IntegrationRecord) -> str:
    try:
        return record.access_token or ""
    except UndecryptedIntegrationSecretError:
        return record.sensitive_config.get("access_token") or ""


def _snapshot(record: IntegrationRecord) -> IntegrationSnapshot:
    # A secret field that no configured key can decrypt reads back as a raw string, not a dict.
    if not isinstance(record.sensitive_config, Mapping):
        raise UndecryptedIntegrationSecretError()
    try:
        return IntegrationSnapshot(
            id=record.id,
            reference=record.reference,
            kind=record.kind,
            integration_id=record.integration_id,
            auth_type=record.auth_type,
            config=copy.deepcopy(dict(record.config)),
            sensitive_config=copy.deepcopy(dict(record.sensitive_config)),
            errors=record.errors,
        )
    except ValidationError as error:
        raise contract_error(error, "integration snapshot") from None
