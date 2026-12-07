"""Resolve the config of a connector call in Django, so the connector gateway service needs no database access.

Django reads the source's job inputs and every integration row that the inputs point at, refreshes an
OAuth token that would expire before the call can end, and sends the values with the call. The service
installs the snapshots with `SnapshotBackend`. When a connector in the service still needs a new token,
the service answers `token_refresh_required`, and Django calls `refresh_integrations` and sends the call
again one time.
"""

import copy
from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import Any

from posthog.cloud_utils import is_cloud
from posthog.integrations import (
    AuthType,
    IntegrationManager,
    IntegrationNotFound,
    IntegrationRecord,
    UndecryptedIntegrationSecretError,
)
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
from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.oauth_pointers import (
    OAuthPointerShapeError,
    pointer_at,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry

# Time for the request to reach the service and for the connector to start, added to the timeout of the action.
REFRESH_MARGIN_SECONDS = 60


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
) -> ResolvedConfig:
    """The job inputs and a snapshot of each integration row that they point at.

    A pointer to a row that does not exist gets no snapshot, so the connector raises its usual error
    when it reads the row. A token refresh that fails does not raise: the snapshot holds the old token
    and the error of the row, as the row does after a failed refresh in Django.
    """
    source = SourceRegistry.get_source(source_type)
    ids = _pointed_integration_ids(source.oauth_pointer_paths, job_inputs)
    records = IntegrationManager.any.get_many(team.id, ids)
    expires_within_seconds = ACTIONS[action].timeout_seconds + REFRESH_MARGIN_SECONDS
    return ResolvedConfig(
        source_type=str(source_type),
        job_inputs=copy.deepcopy(dict(job_inputs)),
        integrations=[
            _snapshot(_refreshed_if_expiring(records[id], expires_within_seconds)) for id in ids if id in records
        ],
        api_version=api_version,
    )


def resolve_source_config(source: ExternalDataSource, *, action: ConnectorAction) -> ResolvedConfig:
    """`resolve_config` for a stored source."""
    return resolve_config(
        source.team,
        source.source_type,
        SourceInputsStore.load(source),
        action=action,
        api_version=source.api_version,
    )


def snapshot_integrations(
    team_id: int, integration_ids: Collection[int], *, action: ConnectorAction
) -> list[IntegrationSnapshot]:
    """Snapshots of the integration rows a call names directly, such as the integration of a destination test.

    A row that does not exist gets no snapshot, as in `resolve_config`.
    """
    ids = list(dict.fromkeys(integration_ids))
    records = IntegrationManager.any.get_many(team_id, ids)
    expires_within_seconds = ACTIONS[action].timeout_seconds + REFRESH_MARGIN_SECONDS
    return [_snapshot(_refreshed_if_expiring(records[id], expires_within_seconds)) for id in ids if id in records]


def refresh_integrations(
    team_id: int, config: ResolvedConfig, *, integration_ids: Collection[int] | None = None
) -> ResolvedConfig:
    """`config` with new OAuth tokens, after the service answered `token_refresh_required`.

    Refreshes the rows in `integration_ids`, or every OAuth row of `config` when it is None. A row
    refreshes only while it still stores the token that the service held, so a row that another
    worker refreshed in the meantime comes back with that worker's token and no second refresh.
    """
    snapshots: list[IntegrationSnapshot] = []
    for snapshot in config.integrations:
        if not _can_refresh(snapshot.kind, snapshot.auth_type) or (
            integration_ids is not None and snapshot.id not in integration_ids
        ):
            snapshots.append(snapshot)
            continue
        try:
            record = IntegrationManager.any.get(team_id, snapshot.id)
        except IntegrationNotFound:
            # The row was deleted after the first call. The connector raises its usual error without it.
            continue
        if _stored_access_token(record) == (snapshot.sensitive_config.get("access_token") or ""):
            record = OauthIntegration(record).refresh_access_token()
        snapshots.append(_snapshot(record))
    return ResolvedConfig(
        source_type=config.source_type,
        job_inputs=config.job_inputs,
        integrations=snapshots,
        api_version=config.api_version,
    )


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


def _pointed_integration_ids(paths: Collection[tuple[str, ...]], job_inputs: Mapping[str, Any]) -> list[int]:
    ids: list[int] = []
    for path in sorted(paths):
        try:
            pointer = pointer_at(job_inputs, path)
        except OAuthPointerShapeError:
            # A connector that reads this pointer raises the same error in the service.
            continue
        if pointer is not None and pointer.integration_id not in ids:
            ids.append(pointer.integration_id)
    return ids


def _can_refresh(kind: str, auth_type: str) -> bool:
    return auth_type == AuthType.OAUTH and kind in OauthIntegration.supported_kinds


def _refreshed_if_expiring(record: IntegrationRecord, expires_within_seconds: float) -> IntegrationRecord:
    if not _can_refresh(record.kind, record.auth_type):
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
