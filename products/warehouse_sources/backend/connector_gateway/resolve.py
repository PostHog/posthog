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
    CustomOAuth2RefreshError,
    CustomOAuth2Snapshot,
    IntegrationSnapshot,
    ManagedWarehouseEndpoint,
    ResolvedConfig,
    TeamContext,
)
from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.models.custom_oauth2_integration import (
    CustomOAuth2Integration,
    get_custom_oauth2_integration,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.oauth_pointers import (
    OAuthPointerShapeError,
    pointer_at,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.auth import (
    OAuth2AuthRequestError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.source import CustomSource

# Time for the request to reach the service and for the connector to start, added to the timeout of the action.
REFRESH_MARGIN_SECONDS = 60

# The Custom source actions that read its OAuth2 row, and whether each is a preview. Its other actions
# read only the manifest.
_CUSTOM_OAUTH2_PREVIEW_BY_ACTION: Mapping[ConnectorAction, bool] = {
    ConnectorAction.SOURCE_VALIDATE_CREDENTIALS: False,
    ConnectorAction.SOURCE_PREVIEW_RESOURCE: True,
}
_CUSTOM_OAUTH2_INPUT_KEYS = ("auth_oauth2_integration_id", "auth_oauth2_client_secret", "auth_oauth2_refresh_token")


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
    source_id: str | None = None,
    owner_user_id: int | None = None,
) -> ResolvedConfig:
    """The job inputs and a snapshot of each integration row that they point at.

    A pointer to a row that does not exist gets no snapshot, so the connector raises its usual error
    when it reads the row. A token refresh that fails does not raise: the snapshot holds the old token
    and the error of the row, as the row does after a failed refresh in Django.

    For the Custom source, `source_id` and `owner_user_id` are the arguments of the call. Django does
    the OAuth2 row writes of the call here, so the returned job inputs can point at a new row.
    """
    source = SourceRegistry.get_source(source_type)
    ids = _pointed_integration_ids(source.oauth_pointer_paths, job_inputs)
    records = IntegrationManager.any.get_many(team.id, ids)
    expires_within_seconds = ACTIONS[action].timeout_seconds + REFRESH_MARGIN_SECONDS
    resolved_inputs = copy.deepcopy(dict(job_inputs))
    custom_oauth2_snapshots: list[CustomOAuth2Snapshot] = []
    if isinstance(source, CustomSource) and action in _CUSTOM_OAUTH2_PREVIEW_BY_ACTION:
        resolved_inputs, custom_oauth2_snapshots = _resolve_custom_oauth2(
            source,
            team.id,
            resolved_inputs,
            preview=_CUSTOM_OAUTH2_PREVIEW_BY_ACTION[action],
            source_id=source_id,
            owner_user_id=owner_user_id,
            expires_within_seconds=expires_within_seconds,
        )
    return ResolvedConfig(
        source_type=str(source_type),
        job_inputs=resolved_inputs,
        integrations=[
            _snapshot(_refreshed_if_expiring(records[id], expires_within_seconds)) for id in ids if id in records
        ],
        api_version=api_version,
        custom_oauth2_integrations=custom_oauth2_snapshots,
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


def refresh_integrations(
    team_id: int, config: ResolvedConfig, *, integration_ids: Collection[int | str] | None = None
) -> ResolvedConfig:
    """`config` with new OAuth tokens, after the service answered `token_refresh_required`.

    Refreshes the rows in `integration_ids`, or every OAuth row of `config` when it is None. An int
    names an `Integration` row and a str names a Custom source OAuth2 row. A row refreshes only while it
    still stores the token that the service held, so a row that another worker refreshed in the
    meantime comes back with that worker's token and no second refresh.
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
    custom_oauth2_snapshots: list[CustomOAuth2Snapshot] = []
    for custom_snapshot in config.custom_oauth2_integrations:
        if integration_ids is not None and custom_snapshot.id not in integration_ids:
            custom_oauth2_snapshots.append(custom_snapshot)
            continue
        refreshed = _refreshed_custom_oauth2(team_id, custom_snapshot)
        if refreshed is not None:
            custom_oauth2_snapshots.append(refreshed)
    return ResolvedConfig(
        source_type=config.source_type,
        job_inputs=config.job_inputs,
        integrations=snapshots,
        api_version=config.api_version,
        custom_oauth2_integrations=custom_oauth2_snapshots,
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


def _resolve_custom_oauth2(
    source: CustomSource,
    team_id: int,
    job_inputs: dict[str, Any],
    *,
    preview: bool,
    source_id: str | None,
    owner_user_id: int | None,
    expires_within_seconds: float,
) -> tuple[dict[str, Any], list[CustomOAuth2Snapshot]]:
    config = source.parse_config(job_inputs)
    integration = source.resolve_oauth2_integration(
        config, team_id, preview=preview, source_id=source_id, owner_user_id=owner_user_id
    )
    # The call reads the config that the row adoption rewrote: a row pointer, and no static secret.
    resolved_inputs = dict(job_inputs)
    for key in _CUSTOM_OAUTH2_INPUT_KEYS:
        value = getattr(config, key)
        if value:
            resolved_inputs[key] = value
        else:
            resolved_inputs.pop(key, None)
    if integration is None:
        return resolved_inputs, []
    refresh_error: CustomOAuth2RefreshError | None = None
    if not integration.access_token or integration.access_token_expired(
        time_threshold=timedelta(seconds=expires_within_seconds)
    ):
        refresh_error = _refresh_custom_oauth2(integration, stale_access_token=integration.access_token)
    return resolved_inputs, [_custom_oauth2_snapshot(integration, refresh_error)]


def _refreshed_custom_oauth2(team_id: int, snapshot: CustomOAuth2Snapshot) -> CustomOAuth2Snapshot | None:
    try:
        integration = get_custom_oauth2_integration(snapshot.id, team_id)
    except CustomOAuth2Integration.DoesNotExist:
        # The row was deleted after the first call. The connector raises its usual error without it.
        return None
    if _optional_str(integration.external_data_source_id) != snapshot.external_data_source_id:
        # The row was bound to a source after Django authorized it, so authorize it again on a new call.
        return None
    refresh_error = _refresh_custom_oauth2(integration, stale_access_token=snapshot.access_token)
    return _custom_oauth2_snapshot(integration, refresh_error)


def _refresh_custom_oauth2(
    integration: CustomOAuth2Integration, *, stale_access_token: str | None
) -> CustomOAuth2RefreshError | None:
    # A failed refresh does not raise here. The connector raises it from the snapshot, at the same
    # point and with the same message as a failed refresh in Django.
    try:
        integration.refresh_and_persist(stale_access_token=stale_access_token)
    except OAuth2AuthRequestError as error:
        return CustomOAuth2RefreshError(
            message=str(error), error_code=error.error_code, is_permanent=error.is_permanent
        )
    return None


def _optional_str(value: object) -> str | None:
    return None if value is None else str(value)


def _custom_oauth2_snapshot(
    integration: CustomOAuth2Integration, refresh_error: CustomOAuth2RefreshError | None
) -> CustomOAuth2Snapshot:
    return CustomOAuth2Snapshot(
        id=str(integration.id),
        external_data_source_id=_optional_str(integration.external_data_source_id),
        created_by_id=integration.created_by_id,
        config=copy.deepcopy(dict(integration.config)),
        access_token=integration.access_token,
        token_expiry=integration.sensitive_config.get("token_expiry"),
        refresh_error=refresh_error,
    )
