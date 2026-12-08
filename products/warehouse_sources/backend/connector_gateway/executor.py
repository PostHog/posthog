from collections.abc import Mapping
from typing import Any, Optional, Protocol, runtime_checkable

from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.types import SourceKey


class ConnectorExecutor(Protocol):
    """The source calls that open a connection to the customer's system.

    Each method takes the source type and the parsed config instead of a source instance, so that
    an implementation can run the call in a different process.
    """

    def validate_credentials(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        source_id: Optional[str] = None,
        owner_user_id: Optional[int] = None,
    ) -> tuple[bool, str | None]: ...

    def validate_credentials_for_access_method(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        access_method: str,
        *,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]: ...

    def get_schemas(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]: ...

    def describe_pinned_schema(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        name: str,
        schema_metadata: Mapping[str, Any],
    ) -> SourceSchema | None: ...

    def get_endpoint_permissions(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        endpoints: list[str],
        *,
        api_version: str | None = None,
    ) -> dict[str, str | None]: ...

    def get_connection_metadata(
        self, source_type: SourceKey, config: Config, team_id: int, *, require_ssl: bool = False
    ) -> dict[str, Any] | None:
        """`None` when the source has no connection metadata call."""
        ...


@runtime_checkable
class _ValidatesForAccessMethod(Protocol):
    def validate_credentials_for_access_method(
        self,
        config: Any,
        team_id: int,
        access_method: str,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]: ...


class LocalExecutor:
    """Runs each call on the registered source class in this process."""

    def validate_credentials(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        source_id: Optional[str] = None,
        owner_user_id: Optional[int] = None,
    ) -> tuple[bool, str | None]:
        # Only `CustomSource.validate_credentials` accepts these arguments, so they go to the
        # source only when the caller sets them.
        custom_source_kwargs: dict[str, Any] = {}
        if source_id is not None:
            custom_source_kwargs["source_id"] = source_id
        if owner_user_id is not None:
            custom_source_kwargs["owner_user_id"] = owner_user_id
        return SourceRegistry.get_source(source_type).validate_credentials(
            config, team_id, schema_name=schema_name, api_version=api_version, **custom_source_kwargs
        )

    def validate_credentials_for_access_method(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        access_method: str,
        *,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]:
        source = SourceRegistry.get_source(source_type)
        if not isinstance(source, _ValidatesForAccessMethod):
            raise TypeError(f"Source type {source_type} has no access-method credential check")
        return source.validate_credentials_for_access_method(
            config,
            team_id,
            access_method,
            schema_name=schema_name,
            api_version=api_version,
            require_ssl=require_ssl,
        )

    def get_schemas(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return SourceRegistry.get_source(source_type).get_schemas(
            config, team_id, names=names, force_refresh=force_refresh, api_version=api_version
        )

    def describe_pinned_schema(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        name: str,
        schema_metadata: Mapping[str, Any],
    ) -> SourceSchema | None:
        return SourceRegistry.get_source(source_type).describe_pinned_schema(config, team_id, name, schema_metadata)

    def get_endpoint_permissions(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        endpoints: list[str],
        *,
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        return SourceRegistry.get_source(source_type).get_endpoint_permissions(
            config, team_id, endpoints, api_version=api_version
        )

    def get_connection_metadata(
        self, source_type: SourceKey, config: Config, team_id: int, *, require_ssl: bool = False
    ) -> dict[str, Any] | None:
        fetch_metadata = getattr(SourceRegistry.get_source(source_type), "get_connection_metadata", None)
        if not callable(fetch_metadata):
            return None
        return fetch_metadata(config, team_id, require_ssl=require_ssl)


def get_executor(team_id: int) -> ConnectorExecutor:
    """Return the executor for this team's source calls; a remote executor comes in a later change."""
    return LocalExecutor()
