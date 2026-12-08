"""Helpers for external data source API requests."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from django.db.models import Q, QuerySet

from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

from products.data_warehouse.backend.facade.api import (
    DirectQueryEngine,
    apply_on_refresh as apply_sql_warehouse_refresh_migration,
    get_postgres_source_location,
    is_multi_schema_capable_sql_source,
    source_namespace_is_blank,
)
from products.warehouse_sources.backend.facade.connector_executor import ConnectorExecutor
from products.warehouse_sources.backend.facade.contracts import (
    UNREADABLE_WAREHOUSE_SOURCE_USAGE_TYPE,
    UPDATE_SHARED_CREDENTIALS_PARAM,
    WAREHOUSE_SOURCE_USAGE_TYPE,
    ConnectorGatewayUnavailableError,
)
from products.warehouse_sources.backend.facade.models import MANAGED_WAREHOUSE_SOURCE_PREFIX, ExternalDataSource
from products.warehouse_sources.backend.facade.source_config import (
    SourceFieldCredentialAccountSelectConfig,
    SourceFieldOauthAccountSelectConfig,
    SourceFieldOauthConfig,
    SourceFieldSelectConfig,
    SourceFieldSwitchGroupConfig,
)
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore, UnreadableSourceInputsError
from products.warehouse_sources.backend.facade.source_management import (
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    NEW_SOURCE_TYPE_PAUSED_MESSAGE,
    SOURCE_TYPE_PAUSED_MESSAGE,
    AnySource,
    Config,
    FieldType,
    SourceSchema,
    is_source_type_paused,
    source_requires_ssl,
)
from products.warehouse_sources.backend.facade.source_secrets import (
    field_name_variants,
    get_integration_error_redaction_values as get_integration_error_redaction_values,
    get_nonsensitive_and_sensitive_field_names as get_nonsensitive_and_sensitive_field_names,
    get_sensitive_field_names as get_sensitive_field_names,
    redact_error_message as redact_error_message,
    source_secret_values,
)
from products.warehouse_sources.backend.facade.types import ManagedWarehouseSQLMode, SourceKey
from products.warehouse_sources.backend.presentation.views.external_data_source.source_type_field import (
    resolve_known_source_key,
)

if TYPE_CHECKING:
    from posthog.integrations import IntegrationUsage

    from products.access_control.backend.facade.user_access_control import AccessControlLevel, UserAccessControl

_SOURCE_USAGE_TYPES = frozenset({WAREHOUSE_SOURCE_USAGE_TYPE, UNREADABLE_WAREHOUSE_SOURCE_USAGE_TYPE})

REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE = "Could not fetch schemas from source."

RESERVED_SOURCE_NAME_MESSAGE = "This source name is reserved by PostHog."

INVALID_CREDENTIALS_FALLBACK_MESSAGE = (
    "We couldn't validate those credentials. Check they're correct and have the required access, then try again."
)

UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE = (
    "One of the values you entered contains an unsupported character, such as a curly quote. "
    "Copy the value again from your provider and paste only the value."
)

UNVERIFIED_CONNECTION_WARNING = (
    "Source saved, but the API could not reach the database. Syncs and live queries connect "
    "from other services and can still work. Details: {error}"
)


def _source_unavailable_message(source_type: str) -> str:
    # A source with no schema discovery is an unreleased scaffold the UI normally hides. Tell the
    # user it isn't ready rather than exposing the internal "schema discovery" wording.
    return (
        f"The {source_type} source isn't available to connect yet. "
        "Choose a different source, or contact support if you were expecting it."
    )


def _canonical_legacy_managed_warehouse_source(
    queryset: QuerySet[ExternalDataSource],
) -> ExternalDataSource | None:
    candidates = (
        queryset.select_related(None)
        .filter(ExternalDataSource.legacy_managed_warehouse_q())
        .only(
            "id",
            "team_id",
            "created_at",
            "prefix",
            "connection_metadata",
            "source_type",
            "access_method",
            "direct_query_enabled",
            "job_inputs",
        )
        .order_by("-created_at")
    )
    return next(
        (source for source in candidates if source.managed_warehouse_sql_mode == ManagedWarehouseSQLMode.EXTERNAL),
        None,
    )


def _hide_noncanonical_managed_warehouse_sources(
    queryset: QuerySet[ExternalDataSource], canonical_source: ExternalDataSource | None
) -> QuerySet[ExternalDataSource]:
    hidden_sources = Q(prefix=MANAGED_WAREHOUSE_SOURCE_PREFIX)
    if canonical_source is not None:
        hidden_sources &= ~Q(pk=canonical_source.pk)
    return queryset.exclude(hidden_sources)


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


class SourceTypePausedAPIError(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = SOURCE_TYPE_PAUSED_MESSAGE
    default_code = "source_type_paused"


def refuse_if_source_type_paused(team_id: int, source_type: object, *, new_source: bool = False) -> None:
    """Refuse a request that would connect to a source of a type `warehouse-sources-paused` pauses.

    The submitted name is resolved to its registry key first, because the endpoints accept other
    spellings of a type and the flag matches the registry key. With `new_source`, the message says
    that setup is paused, because a source that does not exist yet has no syncs or data to keep.
    """
    if not isinstance(source_type, str) or not source_type:
        return
    try:
        source_key = resolve_known_source_key(source_type)
    except ValueError:
        return
    if is_source_type_paused(team_id, str(source_key)):
        raise SourceTypePausedAPIError(NEW_SOURCE_TYPE_PAUSED_MESSAGE if new_source else None)


def _exception_text(error: Exception) -> str:
    message = " ".join(str(arg) for arg in error.args if arg is not None) or str(error)
    return f"{type(error).__name__}: {message}"


def _classify_refresh_schemas_error(source: AnySource | None, error: Exception) -> tuple[str, bool]:
    # The gateway did not finish the call, so the source's error patterns say nothing about it. It is a
    # PostHog failure, so it stays unexpected and the caller reports it.
    if isinstance(error, ConnectorGatewayUnavailableError):
        return error.message, False
    error_text = _exception_text(error)
    normalized_error_text = error_text.lower()
    matched_source_error = False

    if source is not None:
        for pattern, friendly_message in source.get_non_retryable_errors().items():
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


def _credentials_validation_failed(source: AnySource, team_id: int, error: Exception) -> tuple[bool, str | None]:
    """Fallback result for an *unexpected* exception raised by a source's credential probe.

    Sources are expected to catch their own errors and return ``(False, message)``. One that raises
    instead would 500 the create/update request and show someone mid-onboarding an opaque server
    error, so capture it for us and hand back an actionable message — the same treatment schema
    discovery already gives an unexpected error just below the credential check."""
    capture_exception(error, {"source_type": str(source.source_type), "team_id": team_id})
    # http.client encodes header values as latin-1, so a key pasted with a curly quote or similar
    # character fails mid-request in any source that doesn't check the value up front.
    if isinstance(error, UnicodeEncodeError):
        return False, UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE
    # The credentials were never checked, so do not tell the user that they are wrong.
    if isinstance(error, ConnectorGatewayUnavailableError):
        return False, error.message
    return False, INVALID_CREDENTIALS_FALLBACK_MESSAGE


def get_oauth_integration_kinds(fields: list[FieldType]) -> set[str]:
    """The integration kinds a source connects with, declared by its `oauth` fields (`kind`) and its
    `oauth-account-select` fields (`integrationKind`). Every OAuth account listing is served by one
    endpoint that takes an integration id from the caller, so this is what the endpoint checks that id
    against — a Google integration id must not be able to route its token into the LinkedIn Ads client
    just because both rows belong to the caller's team.

    Both field types are read because a source can list accounts without rendering a picker: GitHub
    serves repositories to its own component off a plain `oauth` field."""
    kinds: set[str] = set()
    for field in fields:
        if isinstance(field, SourceFieldOauthAccountSelectConfig):
            kinds.add(field.integrationKind)
        elif isinstance(field, SourceFieldOauthConfig):
            kinds.add(field.kind)
        elif isinstance(field, SourceFieldSwitchGroupConfig):
            kinds.update(get_oauth_integration_kinds(field.fields))
        elif isinstance(field, SourceFieldSelectConfig):
            for option in field.options:
                if option.fields:
                    kinds.update(get_oauth_integration_kinds(option.fields))
    return kinds


def get_credential_account_field_names(fields: list[FieldType]) -> set[str]:
    """The field names a source's credential account pickers are allowed to be handed.

    The listing endpoint takes connection details straight from a form that has not been submitted,
    so without this it would accept any key the caller invented and hand it to `parse_config`.
    Collecting the names the source itself declared holds the endpoint to the credentials a picker
    genuinely needs, and leaves a source that declares no such picker unable to reach it at all."""
    names: set[str] = set()
    for field in fields:
        if isinstance(field, SourceFieldCredentialAccountSelectConfig):
            names.update(field.credentialFields)
            if field.integrationField:
                names.add(field.integrationField)
        elif isinstance(field, SourceFieldSwitchGroupConfig):
            names.update(get_credential_account_field_names(field.fields))
        elif isinstance(field, SourceFieldSelectConfig):
            for option in field.options:
                if option.fields:
                    names.update(get_credential_account_field_names(option.fields))
    return names


def _stored_key(data: Mapping[str, Any], name: str) -> str | None:
    """The key `data` holds a declared field under, or None when it holds neither spelling.

    Prefers the declared spelling when both are present, matching how config parsing
    resolves the alias.
    """
    return next((key for key in field_name_variants(name) if key in data), None)


def _stored_value(data: Mapping[str, Any], name: str) -> Any:
    """The value `data` holds for a declared field under either spelling."""
    key = _stored_key(data, name)
    return data[key] if key is not None else None


@frozen
class DeclaredFieldNames:
    """Declared field names that need special handling when reading or merging job_inputs.

    `hyphenated` are names the source declares with a hyphen. `dataclasses.asdict()` persists
    the Python attribute name instead, so stored configs can hold either spelling.
    `switch_groups` are switch-group container names, whose stored value is a nested dict.
    """

    hyphenated: set[str]
    switch_groups: set[str]


def get_declared_field_names(fields: list[FieldType]) -> DeclaredFieldNames:
    """Collect hyphenated and switch-group field names, flattened across all nesting levels."""
    hyphenated: set[str] = set()
    switch_groups: set[str] = set()

    for field in fields:
        if "-" in field.name:
            hyphenated.add(field.name)
        if isinstance(field, SourceFieldSwitchGroupConfig):
            switch_groups.add(field.name)
            nested = get_declared_field_names(field.fields)
            hyphenated.update(nested.hyphenated)
            switch_groups.update(nested.switch_groups)
        elif isinstance(field, SourceFieldSelectConfig):
            for option in field.options:
                if option.fields:
                    nested = get_declared_field_names(option.fields)
                    hyphenated.update(nested.hyphenated)
                    switch_groups.update(nested.switch_groups)

    return DeclaredFieldNames(hyphenated=hyphenated, switch_groups=switch_groups)


def restore_declared_field_names(data: dict, hyphenated: set[str]) -> dict:
    """Return a copy of data re-keyed to the names the source config declares.

    A hyphenated field round-trips through `dataclasses.asdict()`, which writes the Python
    attribute name ("temporary_dataset") rather than the declared one ("temporary-dataset").
    Clients key off the declared name, so restore it. When both spellings are present the
    declared one wins, matching how config parsing prefers the alias.
    """
    if not hyphenated:
        return data

    variants = {name.replace("-", "_"): name for name in hyphenated}
    result: dict = {}
    for key, value in data.items():
        declared = variants.get(key)
        if declared is not None:
            if declared in data:
                continue
            key = declared
        if isinstance(value, dict):
            value = restore_declared_field_names(value, hyphenated)
        result[key] = value
    return result


# Config metadata keys that are always safe to include in nested dicts
_CONFIG_META_KEYS = {"selection", "enabled"}

# CDC config lives in job_inputs but isn't part of any source's user-facing form field
# tree, so it would otherwise be stripped from API reads as "unknown". None of these are
# secrets — they're operational config the Configuration page needs to render CDC state.
_CDC_EXPOSED_JOB_INPUT_KEYS = {
    "cdc_enabled",
    "cdc_management_mode",
    "cdc_slot_name",
    "cdc_publication_name",
    "cdc_auto_drop_slot",
    "cdc_lag_warning_threshold_mb",
    "cdc_lag_critical_threshold_mb",
    "cdc_consistent_point",
}


def strip_sensitive_from_dict(data: dict, nonsensitive: set[str], sensitive: set[str]) -> dict:
    """Return a copy of data with sensitive and unknown keys removed.

    Keys in the nonsensitive set or config metadata keys are kept.
    Keys in the sensitive set or not in any known set are stripped.
    Nested dicts are processed recursively.
    """
    result: dict = {}
    for key, value in data.items():
        if key in sensitive:
            continue
        if key not in nonsensitive and key not in _CONFIG_META_KEYS:
            continue
        if isinstance(value, dict):
            result[key] = strip_sensitive_from_dict(value, nonsensitive, sensitive)
        else:
            result[key] = value
    return result


def get_error_redaction_values(
    source: ExternalDataSource, job_inputs: Mapping[str, Any] | None = None
) -> frozenset[str]:
    """The stored secret values of a source, to mask wherever they appear in its error messages.

    ``job_inputs`` are inputs that the caller already loaded, so a list does not read each credentials row again.
    """
    if job_inputs is None:
        try:
            job_inputs = SourceInputsStore.load(source)
        except UnreadableSourceInputsError:
            return frozenset()
    return source_secret_values(source.source_type, job_inputs)


# Fields whose change could redirect the database connection to a different server
# (and therefore exfiltrate credentials via a poisoned SSH tunnel — VERIA-311).
_SSH_TUNNEL_CONNECTION_FIELDS = ("enabled", "host", "port")

# Top-level job_input fields that name the connection target. Changing any of them
# repoints the source at a different server, so preserved credentials must not be
# reused without re-entry (e.g. ServiceNow's `instance_url` could otherwise be swapped
# to an attacker host that then receives the stored API key / password — VERIA-311).
_CONNECTION_TARGET_FIELDS = ("host", "instance_url")


def _coerce_connection_target(value: Any) -> str:
    """Normalize a connection-target value for comparison.

    Scalars are coerced to strings to ignore type drift between stored values
    (often strings) and JSON-parsed input (bools/ints). Only `None` collapses to ""
    — `or ""` would also swallow falsy-but-meaningful values like `False` and 0,
    making stored "False" falsely diverge from JSON `false`.
    """
    return "" if value is None else str(value)


def connection_target_changed(existing: Any, incoming: Any) -> bool:
    """True if a named connection-target field actually moved to a different target.

    An unset field and a blank one name the same (absent) target, so collapsing them keeps the
    gate off an edit that changes nothing: the edit form submits a blank for every declared field
    the stored source never had, and treating that as a retarget blocks the whole form behind a
    credential re-entry that does not apply.
    """
    return _coerce_connection_target(existing) != _coerce_connection_target(incoming)


def ssh_tunnel_connection_changed(existing: Any, incoming: Any) -> bool:
    """True if the SSH tunnel's connection target (enabled/host/port) changed."""
    existing = existing if isinstance(existing, dict) else {}
    incoming = incoming if isinstance(incoming, dict) else {}

    return any(connection_target_changed(existing.get(key), incoming.get(key)) for key in _SSH_TUNNEL_CONNECTION_FIELDS)


# Nested containers that keep their secrets one level down, not at the top level: the
# SourceFieldSelectConfig ones (Stripe `auth_method`, Snowflake `auth_type`, Kafka
# `authentication`) key their selected branch as `selection`; the SourceFieldSwitchGroupConfig
# one (Billomat's `registered_app`) keys it as `enabled` instead, but the same carried-over-
# secret check below applies either way.
_NESTED_AUTH_CONTAINERS = ("auth_method", "auth_type", "authentication", "aws_auth", "registered_app")

# Secrets the edit form can never re-supply (parsed into the individual fields on create, then
# stripped from API reads and hidden in the edit form), so gating credential re-entry on them would
# permanently block host changes. Excluded from the gate but still preserved by the merge: MongoDB
# connects via `connection_string`, while SQL sources use the individual fields and gate `password`.
_CREATION_ONLY_SECRET_FIELDS = frozenset({"connection_string"})


def has_preserved_credentials(
    existing: dict[str, Any],
    incoming: dict[str, Any],
    sensitive_fields: set[str],
    nested_containers: Iterable[str] = _NESTED_AUTH_CONTAINERS,
) -> bool:
    """True if any stored secret would be reused because the update didn't re-supply it.

    Checks both top-level secret fields and the nested containers where sources like
    ServiceNow, Stripe and Snowflake keep their credentials. Used to force credential
    re-entry when the connection target changes, so a redirected host can't receive a
    preserved secret. A secret only counts as preserved when it would survive the merge:
    an absent container carries the whole existing block over, a container with the same or no
    selection preserves any field the update omits, and a selection switch replaces the block wholesale.

    Switch groups merge the same way, so callers pass their names too. A switch group carries
    no `selection`, which reads as unchanged and lands on the omitted-field check — the branch
    that matches how the merge treats them. A group declared with a hyphen can be stored under
    either spelling, so containers are resolved the same way the merge resolves them.
    """
    if any(existing.get(key) and not incoming.get(key) for key in sensitive_fields):
        return True

    for container_key in nested_containers:
        existing_container = _stored_value(existing, container_key)
        if not isinstance(existing_container, dict):
            continue
        incoming_container = _stored_value(incoming, container_key)
        if not isinstance(incoming_container, dict):
            # Container not re-supplied — the existing secrets carry over wholesale.
            if any(existing_container.get(key) for key in sensitive_fields):
                return True
            continue
        if existing_container.get("selection") != incoming_container.get(
            "selection", existing_container.get("selection")
        ):
            continue
        if any(existing_container.get(key) and not incoming_container.get(key) for key in sensitive_fields):
            return True

    return False


# The SSH tunnel fields that pick which SSH server receives the tunnel's SSH credentials.
_SSH_TUNNEL_ENDPOINT_FIELDS = ("host", "port")
_SSH_TUNNEL_SECRET_FIELDS = ("password", "passphrase", "private_key")
# Migration 0807 stored the tunnel auth under this key. The config parser reads it before
# the canonical `auth` key, so a stale block under it shadows the auth an update supplies.
_LEGACY_SSH_TUNNEL_AUTH_KEY = "auth_type"


@frozen
class _SshTunnelParts:
    # The tunnel fields other than its auth: enabled, host, port, host_key and the rest.
    settings: dict[str, Any]
    # Read from `auth` or the legacy key. It holds the SSH secrets, so repr must not show it.
    auth: dict[str, Any] = dataclasses.field(repr=False)


def _split_ssh_tunnel_auth(tunnel: dict[str, Any], *, reject_conflict: bool) -> _SshTunnelParts:
    auth_blocks = [tunnel[key] for key in ("auth", _LEGACY_SSH_TUNNEL_AUTH_KEY) if tunnel.get(key)]
    if any(not isinstance(block, dict) for block in auth_blocks):
        raise ValidationError({"job_inputs": {"ssh_tunnel": "SSH tunnel auth must be an object."}})
    if reject_conflict and len(auth_blocks) == 2 and auth_blocks[0] != auth_blocks[1]:
        raise ValidationError(
            {"job_inputs": {"ssh_tunnel": "Send the SSH tunnel auth under `auth` only, not also under `auth_type`."}}
        )
    return _SshTunnelParts(
        settings={key: value for key, value in tunnel.items() if key not in ("auth", _LEGACY_SSH_TUNNEL_AUTH_KEY)},
        auth=auth_blocks[0] if auth_blocks else {},
    )


def merge_ssh_tunnel(existing: Any, incoming: Any) -> dict[str, Any]:
    """Merge a partial SSH tunnel update onto the stored tunnel, with the auth under `auth` only.

    The API response omits the SSH secrets, so an update that keeps the endpoint keeps any secret
    it does not re-supply. An update that changes the host or port must supply a new SSH secret,
    and no stored secret carries over. Otherwise the credential check would send the stored SSH
    password to a server that the editor picked.
    """
    if not isinstance(incoming, dict):
        raise ValidationError({"job_inputs": {"ssh_tunnel": "Must be an object."}})
    incoming_parts = _split_ssh_tunnel_auth(incoming, reject_conflict=True)
    if not isinstance(existing, dict) or not existing:
        return (
            {**incoming_parts.settings, "auth": incoming_parts.auth} if incoming_parts.auth else incoming_parts.settings
        )

    existing_parts = _split_ssh_tunnel_auth(existing, reject_conflict=False)
    endpoint_changed = any(
        key in incoming_parts.settings
        and connection_target_changed(existing_parts.settings.get(key), incoming_parts.settings[key])
        for key in _SSH_TUNNEL_ENDPOINT_FIELDS
    )
    if endpoint_changed and not any(incoming_parts.auth.get(key) for key in _SSH_TUNNEL_SECRET_FIELDS):
        raise ValidationError("Changing the SSH tunnel host or port requires re-entering your SSH credentials.")

    merged_auth = {**incoming_parts.auth} if incoming_parts.auth else {**existing_parts.auth}
    if incoming_parts.auth and not endpoint_changed:
        for key in _SSH_TUNNEL_SECRET_FIELDS:
            if existing_parts.auth.get(key) and not incoming_parts.auth.get(key):
                merged_auth[key] = existing_parts.auth[key]
    return {**existing_parts.settings, **incoming_parts.settings, "auth": merged_auth}


def get_direct_connection_metadata(
    *,
    source_impl: Any,
    source_config: Config,
    team_id: int,
    source_model: ExternalDataSource | None = None,
    fallback: dict[str, Any] | None = None,
    executor: ConnectorExecutor | None = None,
    source_type: SourceKey | None = None,
) -> dict[str, Any]:
    """Fetch a direct source's connection metadata, or `fallback` when it has none or the probe fails.

    The call runs through `executor` when the caller passes it together with `source_type`. `source_impl`
    still classifies a failure.
    """
    fetch_metadata: Callable[[bool], Any]
    if executor is not None and source_type is not None:
        fetch_metadata = lambda require_ssl: executor.get_connection_metadata(  # noqa: E731
            source_type, source_config, team_id, require_ssl=require_ssl
        )
    else:
        metadata_fetcher = getattr(source_impl, "get_connection_metadata", None)
        if not callable(metadata_fetcher):
            return fallback or {}
        fetch_metadata = lambda require_ssl: metadata_fetcher(  # noqa: E731
            source_config, team_id, require_ssl=require_ssl
        )

    require_ssl = source_model is not None and source_requires_ssl(source_model, source_config)

    try:
        metadata = fetch_metadata(require_ssl)
    except Exception as error:
        # Connection metadata is best-effort — we fall back below regardless. An expected
        # user/upstream connection failure (unreachable or misconfigured host, refused connection,
        # bad credentials) is the customer's to fix and is already surfaced by credential
        # validation, so don't capture it as error-tracking noise. Mirrors `refresh_schemas`.
        _, is_expected_source_error = _classify_refresh_schemas_error(source_impl, error)
        if not is_expected_source_error:
            capture_exception(error)
        return fallback or {}

    return metadata if isinstance(metadata, dict) else (fallback or {})


def get_postgres_source_table_location(
    *,
    schema_name: str,
    source_schema: SourceSchema | None,
    default_schema: str | None,
) -> tuple[str | None, str, str]:  # nosemgrep: tuple-return-prefer-dataclass -- grandfathered backlog
    return get_postgres_source_location(
        schema_name=schema_name,
        schema_metadata={
            "source_catalog": source_schema.source_catalog if source_schema else None,
            "source_schema": source_schema.source_schema if source_schema else None,
            "source_table_name": source_schema.source_table_name if source_schema else None,
        },
        default_schema=default_schema,
    )


DIRECT_QUERY_UNSUPPORTED_SOURCE_MESSAGE = "Direct query mode is currently supported only for Postgres, MySQL, Snowflake, Redshift, ClickHouse, MotherDuck, and Trino sources."

# Engines surfaced on a direct connection's `connection_metadata.engine` (duckdb backs direct Postgres).
DIRECT_CONNECTION_ENGINE_CHOICES = [
    "duckdb",
    "postgres",
    "mysql",
    "snowflake",
    "redshift",
    "clickhouse",
    "motherduck",
    "trino",
]


def count_active_sources(team_id: int, source_type: str) -> int:
    return ExternalDataSource.objects.filter(team_id=team_id, source_type=source_type).exclude(deleted=True).count()


def _refresh_name_substitutions(
    engine: DirectQueryEngine | None, *, source: ExternalDataSource, source_schemas: list[Any], team_id: int
) -> dict[str, str]:
    """Legacy-row name remapping applied before schema sync on refresh. The engine adapter's
    remapping wins when it has one (Postgres's bespoke dedup — an empty dict still counts as
    "handled" and suppresses the fallback); otherwise a multi-schema-capable SQL source with a
    blank namespace gets the generic migration. Neither applies to any other source."""
    if engine is not None:
        engine_subs = engine.refresh_name_substitutions(source=source, source_schemas=source_schemas, team_id=team_id)
        if engine_subs is not None:
            return engine_subs
    if source_namespace_is_blank(source) and is_multi_schema_capable_sql_source(source.source_type):
        return apply_sql_warehouse_refresh_migration(source=source, team_id=team_id)
    return {}


def update_shared_credentials_confirmed(request: Any) -> bool:
    """True when the request confirms an edit of credentials that other sources or products also use.

    The client sends the flag as a query parameter or in the body.
    """
    if request is None:
        return False
    value = request.query_params.get(UPDATE_SHARED_CREDENTIALS_PARAM)
    if value is None and isinstance(request.data, Mapping):
        value = request.data.get(UPDATE_SHARED_CREDENTIALS_PARAM)
    return value is True or str(value).lower() == "true"


def denied_source_usages(
    user_access_control: UserAccessControl | None,
    team_id: int,
    usages: Iterable[IntegrationUsage],
    required_level: AccessControlLevel,
) -> set[str]:
    """The ids of the warehouse source usages that the user lacks ``required_level`` access to.

    Credentials that a source shares with other sources must not give a user access that object
    access controls deny on those sources.
    """
    if user_access_control is None:
        return set()
    source_ids = {usage.id for usage in usages if usage.type in _SOURCE_USAGE_TYPES}
    if not source_ids:
        return set()
    sources = ExternalDataSource.objects.filter(team_id=team_id, id__in=source_ids)
    return {
        str(source.id)
        for source in sources
        if not user_access_control.check_access_level_for_object(source, required_level=required_level)
    }
