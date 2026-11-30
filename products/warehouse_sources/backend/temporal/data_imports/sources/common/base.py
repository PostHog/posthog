import datetime
import functools
import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, Generic, Optional, TypeVar, Union, cast

import structlog

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.facade.codebase_detection import Detection, NotDetectable
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_events import WebhookEvents
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3 import WebhookSourceManager

if TYPE_CHECKING:
    from products.cdp.backend.templates.hog_function_template import HogFunctionTemplateDC
    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import RowFilterColumn

from products.warehouse_sources.backend.facade.source_config import (
    SourceConfig,
    SourceFieldConfig,
    SourceFieldCredentialAccountSelectConfig,
    SourceFieldFileUploadConfig,
    SourceFieldInputConfig,
    SourceFieldOauthAccountSelectConfig,
    SourceFieldOauthConfig,
    SourceFieldSelectConfig,
    SourceFieldSSHTunnelConfig,
    SourceFieldSwitchGroupConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.canonical_descriptions import (
    CanonicalDescriptions,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config
from products.warehouse_sources.backend.temporal.data_imports.sources.common.credential_kind import (
    default_credential_kind,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.legacy_oauth import LegacyOAuthGrant
from products.warehouse_sources.backend.temporal.data_imports.sources.common.oauth_pointers import (
    OAuthPointer,
    PointerPath,
    declared_oauth_pointer_paths,
    find_in_use_oauth_slot,
    pointer_at,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.common.source_helpers import (
    is_unreachable_vendor_error,
    unreachable_vendor_message,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import (
    ResumableData,
    SourceInputs,
    SourceResponse,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs import get_config_for_source
from products.warehouse_sources.backend.types import IncrementalField, SourceKey

logger = structlog.get_logger(__name__)

MARKETING_ANALYTICS_SUGGESTED_TABLE_TOOLTIP = "Required for Marketing analytics to work with this source."


def _incremental_field_labels(fields: list[IncrementalField]) -> list[str]:
    labels = []
    for f in fields:
        label = f.get("label") or f.get("field")
        if label:
            labels.append(label)
    return labels


def _documented_table_from_schema(schema: SourceSchema, canonical: Mapping[str, Any]) -> dict[str, Any]:
    """Shape a `SourceSchema` (+ curated canonical entry) into a public-docs table entry."""
    if schema.webhook_only:
        sync_methods = ["Webhook only"]
    else:
        sync_methods = []
        if schema.supports_webhooks:
            sync_methods.append("Webhook")
        if schema.supports_cdc:
            sync_methods.append("CDC")
        if schema.supports_incremental:
            sync_methods.append("Incremental")
        if schema.supports_append and not schema.supports_incremental:
            sync_methods.append("Append only")
        sync_methods.append("Full refresh")

    return {
        "name": schema.name,
        "label": schema.label or schema.name,
        "description": schema.description or canonical.get("description"),
        "sync_methods": sync_methods,
        "incremental_fields": _incremental_field_labels(schema.incremental_fields),
        "primary_keys": schema.detected_primary_keys or [],
    }


ConfigType = TypeVar("ConfigType", bound=Config)
ConfigType_contra = TypeVar("ConfigType_contra", bound=Config, contravariant=True)

FieldType = Union[
    SourceFieldInputConfig,
    SourceFieldSwitchGroupConfig,
    SourceFieldSelectConfig,
    SourceFieldOauthConfig,
    SourceFieldOauthAccountSelectConfig,
    SourceFieldCredentialAccountSelectConfig,
    SourceFieldFileUploadConfig,
    SourceFieldSSHTunnelConfig,
]

SourceCredentialsValidationResult = tuple[bool, str | None]

# Field names that say where stored credentials connect, and as which account, for any source that
# declares them. The input of the default `credential_identity_fields`.
GENERIC_IDENTITY_FIELDS: frozenset[str] = frozenset(
    {
        "host",
        "port",
        "instance_url",
        "connection_string",
        "ssh_tunnel",
        "user",
        "username",
        "account",
        "account_id",
        "account_sid",
    }
)


def _declared_field_names(fields: Iterable[SourceFieldConfig]) -> Iterator[str]:
    """The names of the form fields at any depth: in switch groups and in the options of a select."""
    for field in fields:
        yield field.name
        if isinstance(field, SourceFieldSwitchGroupConfig):
            yield from _declared_field_names(field.fields)
        elif isinstance(field, SourceFieldSelectConfig):
            for option in field.options:
                yield from _declared_field_names(option.fields or [])


# Label used by sources whose vendor has no meaningful API versioning. Version strings are
# opaque vendor labels (Stripe date versions, semver, names) — never parsed or ordered.
UNVERSIONED_API_VERSION = "v1"

# Wall-clock bound on `probe_new_data` before the import falls back to the full sync.
FAST_RETURN_PROBE_TIMEOUT = datetime.timedelta(minutes=2)


type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]


def _flat_stored_select_fields(
    fields: list[FieldType], flat_stored_selects: Iterable[str]
) -> Iterator[tuple[SourceFieldSelectConfig, set[str]]]:
    """Each select in `flat_stored_selects`, with the names its branches used to store at the top level."""
    top_level_names = {field.name for field in fields}
    for field in fields:
        if isinstance(field, SourceFieldSelectConfig) and field.name in flat_stored_selects:
            # A name that is also a top-level field belongs to that field, as it does in config parsing.
            branch_names = {
                option_field.name for option in field.options for option_field in option.fields or []
            } - top_level_names
            yield field, branch_names


def nest_flat_select_containers(
    job_inputs: dict[str, Any],
    fields: list[FieldType],
    flat_stored_selects: Iterable[str],
    stored: dict[str, Any] | None = None,
) -> dict[str, JsonValue]:
    """Return a copy of job_inputs with the fields of a select branch held only in the select's container.

    A select in `flat_stored_selects` took over fields that older configs and API clients still send at
    the top level. When the container exists too, a top-level value wins only where it differs from
    `stored` and the container leaves that field unchanged.
    """
    nested = dict(job_inputs)
    for field, branch_names in _flat_stored_select_fields(fields, flat_stored_selects):
        flat = {name: nested.pop(name) for name in sorted(branch_names) if name in nested}
        if not flat:
            continue
        container = job_inputs.get(field.name)
        stored_container = (stored or {}).get(field.name)
        stored_values = stored_container if isinstance(stored_container, dict) else {}
        if not isinstance(container, dict):
            options = {option.value for option in field.options}
            if container not in (None, "") and not (isinstance(container, str) and container in options):
                nested.update(flat)
                continue
            # A select sent as a bare string names the chosen branch, as config parsing reads it.
            nested[field.name] = {"selection": container or field.defaultValue, **flat}
            continue
        # An update without a selection keeps the stored branch, as the update merge reads it.
        if container.get("selection", stored_values.get("selection", field.defaultValue)) != field.defaultValue:
            continue
        merged = dict(container)
        for name, value in flat.items():
            if value in (None, "") or value == stored_values.get(name):
                continue
            if merged.get(name) in (None, "", stored_values.get(name)):
                merged[name] = value
        nested[field.name] = merged
    return nested


def keep_flat_branch_copies(
    job_inputs: dict[str, Any], fields: list[FieldType], flat_stored_selects: Iterable[str]
) -> dict[str, JsonValue]:
    """Return a copy of job_inputs with the default branch of each `flat_stored_selects` select also at the top level.

    Workers and API clients from before the select existed read those fields at the top level only.
    Remove this once no such worker can run and the API response no longer promises the flat fields.
    """
    flattened = dict(job_inputs)
    for field, branch_names in _flat_stored_select_fields(fields, flat_stored_selects):
        container = job_inputs.get(field.name)
        if not isinstance(container, dict) or container.get("selection") != field.defaultValue:
            continue
        flattened.update({name: container[name] for name in branch_names if container.get(name) is not None})
    return flattened


def error_message_matches(error_msg: str, patterns: Iterable[str]) -> bool:
    """Case-insensitive match of `error_msg` against `get_non_retryable_errors`/`get_retryable_errors` patterns.

    Vendors don't reliably return the reason phrase casing `requests.raise_for_status()`
    assumes (e.g. Eventbrite sends "UNAUTHORIZED" where the library-generated wording is
    "Unauthorized"), so an exact-case substring check can silently fail to match.
    """
    error_msg_lower = error_msg.lower()
    return any(pattern.lower() in error_msg_lower for pattern in patterns)


CredentialProbe = TypeVar("CredentialProbe", bound=Callable[..., tuple[bool, str | None]])

_GUARDED_PROBE = "_reports_unreachable_vendor"


def _report_unreachable_vendor(probe: CredentialProbe) -> CredentialProbe:
    """Wrap a `validate_credentials` override so that an unreachable vendor gives `(False, message)`.

    The API calls the probe while a person creates or edits a source. A raised transport error there
    shows them a message that blames their credentials. Every other error still raises."""

    @functools.wraps(probe)
    def guarded(self: "_BaseSource[Any]", *args: Any, **kwargs: Any) -> tuple[bool, str | None]:
        try:
            return probe(self, *args, **kwargs)
        except Exception as error:
            if not is_unreachable_vendor_error(error):
                raise
            # The class name only: a transport error message can repeat a URL that holds a credential.
            logger.warning(
                "validate_credentials could not reach the vendor",
                source_type=str(self.source_type),
                error_class=type(error).__name__,
            )
        return False, unreachable_vendor_message(self._vendor_label())

    setattr(guarded, _GUARDED_PROBE, True)
    return cast(CredentialProbe, guarded)


@dataclasses.dataclass(frozen=True)
class VersionDeprecation:
    """Deprecation metadata for a single supported version of a source's vendor API."""

    version: str
    sunset_at: datetime.date | None = None


@dataclasses.dataclass(frozen=True)
class HistoryBackfillBoundaryColumns:
    """The columns a history backfill of one schema is bounded by."""

    # The column whose values each keep their own history, such as an app id.
    scope: str
    report_date: str


class _BaseSource(ABC, Generic[ConfigType]):
    """Base class for all data import sources.

    This class provides common functionality for all sources but does NOT define
    source_for_pipeline - use SimpleSource or ResumableSource instead.
    """

    # Default `False` for every source; `SQLSource` flips to `True` (subclasses opt out
    # via their own override if a driver genuinely can't project columns).
    # `True` means the source lists typed columns at schema discovery and applies
    # `enabled_columns` itself (SELECT projection). Sources left `False` still get column
    # selection — the pipeline drops non-enabled columns just before the Delta write and
    # captures the observed columns into `schema_metadata` after the first sync.
    supports_column_selection: bool = False

    # `True` only for sources that push `row_filters` into their query (SQL WHERE).
    # Sources without pushdown must reject filters — a saved-but-ignored filter would
    # silently sync unfiltered rows.
    supports_row_filters: bool = False

    # `True` only for sources whose discovery reads primary keys off the table itself, so an
    # incremental table with none found has nothing to merge on. Sources left `False` declare
    # the key in code at sync time, and are never asked for one.
    detects_primary_keys: bool = False

    # `True` for sources whose HogQL tables use a PostHog-managed canonical schema
    # (`external_table_definitions`) — Stripe, Paddle, Zendesk. Their query exposes a fixed
    # field set (and powers revenue analytics), so the physical column set must stay complete.
    # Column selection is disabled for these: dropping a canonically-referenced column makes the
    # generated s3() structure miss it and the query fails to resolve the field.
    has_managed_hogql_schema: bool = False

    # Opt-in: set `True` only on sources whose `get_schemas` iterates a static endpoint
    # catalog with NO I/O — no network, no DB, no credentials. Those sources surface their
    # table list in public docs (see `get_documented_tables`). Left `False` for SQL / file /
    # API sources that discover schemas over a live connection, since calling their
    # `get_schemas` with a placeholder config could connect, hang, or close the DB session.
    lists_tables_without_credentials: bool = False

    # `True` only for sources whose engine supports xmin-based incremental replication
    # (Postgres). Gates the xmin sync type at the source-type level; per-table availability is
    # still decided by `SourceSchema.supports_xmin` at discovery. The API branches on this flag
    # instead of naming the source type.
    supports_xmin: bool = False

    # `False` for sources whose incremental sync can replace rows by origin (a file) instead of merging
    # them on a key. A history table orders each key's versions, so the API offers it only where this
    # stays `True`.
    supports_incremental_history: bool = True

    # Direct-only connectors opt out so API clients cannot create a source that is accepted by
    # discovery but can never run a scheduled import.
    supports_scheduled_sync: bool = True

    # For a source PostHog creates and syncs itself, one run at a time, when the data behind it
    # changes (an uploaded file). The API refuses to create one from a request body, and refuses to
    # turn on its schedule, because each scheduled run would bill the same rows again.
    syncs_on_demand: bool = False

    # False keeps the source out of the source catalog, for a source the app sets up through its own
    # flow and never through the generic setup form.
    listed_in_catalog: bool = True

    # Sources with stable upstream resource ids need unfiltered discovery when a stored schema name
    # may no longer match after an upstream rename.
    uses_stable_schema_resource_ids: bool = False

    # Vendor API versions this source implements, as opaque vendor labels (Stripe date
    # versions, semver, names) — never parsed or ordered by the framework. Sources whose
    # vendor has no meaningful API versioning keep the `UNVERSIONED_API_VERSION` default.
    # `ExternalDataSource.api_version` pins one per source instance; the sync pipeline
    # resolves the pin (falling back to `default_version`) into `SourceInputs.api_version`.
    supported_versions: tuple[str, ...] = (UNVERSIONED_API_VERSION,)

    # Version used when a source instance has no pin, and stamped onto newly created sources.
    default_version: str = UNVERSIONED_API_VERSION

    # Vendor API docs/changelog URL — where the vendor announces new API versions. Distinct
    # from `SourceConfig.docsUrl` (the posthog.com docs page for the source).
    api_docs_url: str | None = None

    # Versions from `supported_versions` the vendor has deprecated. Drives the generic
    # in-product deprecation warning; no per-source UI work.
    deprecated_versions: tuple[VersionDeprecation, ...] = ()

    # How far back a first sync reaches, for a source that bounds one. A source that sets this
    # reads `SourceInputs.history_start` instead of resolving a constant against the day it runs.
    # See `sources/common/history_window.py`.
    history_lookback: datetime.timedelta | None = None

    # How the wizard tells that a codebase uses this source. Every released source sets it, and
    # `tests/test_codebase_detection.py` fails for one that does not.
    codebase_detection: Detection | NotDetectable | None = None

    # Makes the wizard send users to the app's new-source form even when every field could be typed in
    # a terminal. Sources whose fields need OAuth, a file upload or an account picker go there anyway.
    setup_requires_ui: bool = False

    def history_lookback_for_schema(
        self, schema_name: str, config: ConfigType | None = None
    ) -> datetime.timedelta | None:
        """How far back a first sync of one schema reaches, or None for no bound.

        Override when tables of one source need different bounds, for example a daily and an hourly
        rollup of the same data, where the hourly table holds 24 rows for every daily row. `config`
        is the source's parsed config, for a source whose depth the user picks at setup; it is None
        when the config could not be read, and an override must still answer in that case.
        """
        return self.history_lookback

    def row_filter_columns_for_schema(self, schema_name: str) -> tuple["RowFilterColumn", ...] | None:
        """The columns a row filter on one schema may use, or None for every column of the table.

        Override in a source whose API filters on a fixed set of fields. An empty tuple means the
        schema accepts no row filter. Only read when `supports_row_filters` is True.
        """
        return None

    def backfills_history_in_place(self, schema_name: str) -> bool:
        return False

    def history_backfill_boundary_columns(self, schema_name: str) -> HistoryBackfillBoundaryColumns | None:
        """The columns a history backfill of one schema is bounded by.

        The backfill records the earliest report date the table holds per scope and loads only the
        history before it, so no report date lands in the table twice. Required for every schema
        `backfills_history_in_place` answers True for: the backfill is refused without it.
        """
        return None

    def history_backfill_refusal(self, config: ConfigType, schema_name: str) -> str | None:
        """Why the source can't obtain the history of one schema with these credentials, or None.

        Checked before a history backfill starts, so a user is told up front instead of the run
        quietly loading nothing.
        """
        return None

    @property
    @abstractmethod
    def source_type(self) -> SourceKey:
        raise NotImplementedError()

    @property
    def _config_class(self) -> type[ConfigType]:
        return cast(type[ConfigType], get_config_for_source(self.source_type))

    def resolve_api_version(self, pinned: str | None) -> str:
        """Effective vendor API version for a source instance's stored pin.

        A present pin is honored verbatim — even one no longer declared — because silently
        moving a customer to another version is the failure mode this framework exists to
        prevent; the vendor API is the real validator of the label. A missing/empty pin
        falls back to `default_version`.
        """
        return pinned or self.default_version

    def get_version_deprecation(self, version: str | None) -> VersionDeprecation | None:
        """Deprecation metadata for the given pin (resolved through the default), if any."""
        effective = self.resolve_api_version(version)
        return next((d for d in self.deprecated_versions if d.version == effective), None)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        """Returns the errors for which the source should be disabled on.

        Returns `dict[str, str | None]`:
            key = a partial error message to match on
            value = a friendly error message to show to users. `None` keeps the raised error message,
                which is what a source wants when that message carries detail no fixed string could
        """

        return {}

    def get_retryable_errors(self) -> set[str]:
        """Returns partial error messages the source already retries internally.

        A source that exhausts its own retries (rate limits, transient 5xx) and re-raises still
        lets Temporal retry the whole activity, so the failure is transient and self-recovering.
        Matching errors are logged at `warning` rather than `exception`, keeping benign,
        recoverable failures out of error tracking as noise.

        Each entry is a partial error message matched against `str(error)`.
        """

        return set()

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        """Customer-facing messages for retryable failures that survived the whole retry budget.

        Entries here do NOT change retryability — a matching failure keeps retrying and the schema
        stays enabled. They only replace the raw driver text the job would otherwise store once
        Temporal's retries run out, so `latest_error` names the failure class and a next action
        instead of leaking connection internals.

        Keys are partial error messages matched against `str(error)`, and should be drawn from
        `get_retryable_errors` — a class the source never retries has no exhaustion to describe.
        `get_non_retryable_errors` is consulted first, so a message matching both keeps the
        non-retryable wording. The finalizer's generic `Transient_Error_Messages` map is consulted
        next, so entries here only apply to classes that map does not name.

        Returns `dict[str, str]`:
            key = a partial error message to match on
            value = the message to store on the failed job
        """

        return {}

    def get_required_parent_schemas(self, schema_name: str) -> list[str]:
        """Sibling schemas `schema_name` reads from the warehouse instead of re-fetching.

        Non-empty only for fan-out children that read their parent from the warehouse
        (`DependentEndpointConfig.parent_source == "warehouse"`). Nothing requires these to
        be enabled: `import_data_activity_sync` checks them per run and falls back to the
        parent API when they aren't usable. Sources built on the shared REST fan-out wire
        this to `required_parents_from_endpoint_configs`.
        """

        return []

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        """Curated, documentation-sourced descriptions for this source's well-known tables/endpoints.

        Keyed by schema/endpoint name (matching what `get_schemas` returns). Each entry may carry a
        table `description`, a `docs_url`, and per-`columns` descriptions. The default empty mapping
        means every table falls back to LLM enrichment. Only meaningful for fixed-schema sources
        (SaaS APIs); SQL sources with arbitrary user schemas leave this empty. Override with a lazy
        import of the source's sibling `canonical_descriptions.py`.
        """

        return {}

    def get_canonical_descriptions_for_table_prefix(self, table_prefix: str) -> CanonicalDescriptions:
        """Curated descriptions adapted to one connected source's physical table names.

        `get_canonical_descriptions` is keyed by source type, so a description that names a physical
        table is written for a source connected without a table prefix, while `build_table_name`
        prepends whatever prefix that source was given. Sources whose descriptions embed table names
        override this to rebuild them for `table_prefix`; almost none do, so the default ignores it.
        """

        return self.get_canonical_descriptions()

    def get_schemas(
        self,
        config: ConfigType,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        """Return the list of schemas available for this source.

        ``force_refresh=True`` instructs the source to bypass any internal cache
        of upstream schema discovery (e.g. paginated API listings). Sources
        without caches can ignore the flag.

        ``api_version`` is the source instance's resolved vendor API version pin (``None``
        means `default_version`) — callers with a source row pass it so a pinned source
        discovers schemas on the version it actually syncs with. Sources whose discovery
        doesn't vary by version can ignore it; sources that consume it resolve with
        ``self.resolve_api_version(api_version)`` (a no-op on already-resolved values)
        instead of special-casing ``None``.
        """
        raise NotImplementedError()

    def describe_pinned_schema(
        self, config: ConfigType, team_id: int, name: str, schema_metadata: Mapping[str, Any]
    ) -> SourceSchema | None:
        """Describe a pinned schema from the definition stored on it, without discovery.

        Discovery can't report a pinned schema (see `SCHEMA_PINNED_METADATA_KEY`), so callers ask
        this first. A source that can rebuild the schema from `schema_metadata` checks that the
        credentials can read the schema's own data, raises the errors a sync raises when they
        can't, and returns the schema. `None` means the caller uses `validate_credentials` and
        `get_schemas`, as for any other schema.
        """
        return None

    def _placeholder_config(self) -> ConfigType:
        """Build a credential-free config instance for static, no-network schema listing.

        Required (no-default) fields are filled with empty placeholders. We construct the
        dataclass directly (bypassing `from_dict`), so no converters or validation run and
        the resulting object only satisfies the `get_schemas` signature — it is never used
        to make a request.
        """
        cls = self._config_class
        kwargs: dict[str, Any] = {}
        for f in dataclasses.fields(cls):
            # `init=False` fields aren't accepted by `__init__`; passing them raises TypeError.
            if not f.init:
                continue
            if f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING:
                continue
            kwargs[f.name] = ""
        return cls(**kwargs)

    def get_documented_tables(self) -> list[dict[str, Any]]:
        """Credential-free table catalog for public documentation (posthog.com).

        Returns one entry per well-known table for fixed-schema sources, merging
        `get_schemas` metadata (sync methods, incremental fields) with curated
        `get_canonical_descriptions`. SQL / file sources (user-defined schemas) return
        ``[]`` so their docs render a generic "discovered from your source" note. Any
        failure degrades to ``[]`` — this must never break the public endpoint.
        """
        if not self.lists_tables_without_credentials:
            return []
        try:
            schemas = self.get_schemas(self._placeholder_config(), team_id=0)
            canonical = self.get_canonical_descriptions()
            return [_documented_table_from_schema(schema, canonical.get(schema.name, {})) for schema in schemas]
        except Exception:
            logger.exception("get_documented_tables failed", source_type=str(self.source_type))
            return []

    @property
    @abstractmethod
    def get_source_config(self) -> SourceConfig:
        raise NotImplementedError()

    def parse_config(self, job_inputs: dict) -> ConfigType:
        return self._config_class.from_dict(
            nest_flat_select_containers(job_inputs, self.get_source_config.fields, self.flat_stored_selects)
        )

    def validate_config(self, job_inputs: dict) -> tuple[bool, list[str]]:
        return self._config_class.validate_dict(
            nest_flat_select_containers(job_inputs, self.get_source_config.fields, self.flat_stored_selects)
        )

    # Selects that took over fields this source used to declare at the top level.
    flat_stored_selects: frozenset[str] = frozenset()

    def serialize_config(self, config: ConfigType) -> dict[str, Any]:
        """Serialize parsed config for storage. Sources may retain rollout-compatible fields."""
        return keep_flat_branch_copies(config.to_dict(), self.get_source_config.fields, self.flat_stored_selects)

    @property
    def webhook_template(self) -> Optional["HogFunctionTemplateDC"]:
        return None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Every override gets the guard, so a new source cannot forget it.
        probe = cls.__dict__.get("validate_credentials")
        if callable(probe) and not getattr(probe, _GUARDED_PROBE, False):
            cls.validate_credentials = _report_unreachable_vendor(probe)  # type: ignore[method-assign]

    def _vendor_label(self) -> str:
        # The label is for a message only, so a source config that cannot build must not hide the result.
        try:
            return self.get_source_config.label or str(self.source_type)
        except Exception:
            return "the vendor"

    def validate_credentials(
        self, config: ConfigType, team_id: int, schema_name: Optional[str] = None, api_version: str | None = None
    ) -> tuple[bool, str | None]:
        """Check whether the provided credentials are valid for this source. Returns an optional error message.

        Every override runs inside a guard that turns an unreachable vendor (a dropped connection, a
        timeout, a server error) into `(False, message)`, so an override can let those errors raise.

        ``api_version`` follows the `get_schemas` contract: the resolved pin of the source
        instance being validated, or ``None`` (→ `default_version`) before a row exists."""
        return True, None

    def probe_new_data(self, config: ConfigType, inputs: SourceInputs) -> bool | None:
        """Whether the source has data past this schema's stored watermark.

        `False` lets the run complete without extracting anything, so only return it when the
        source is provably unchanged. `None` (the default) means "unknown" and runs the normal
        sync, which is also the right answer for any error: never let a probe failure suppress
        a sync. Callers guarantee the schema is incremental/append, past its initial sync, and
        has no repair work pending.

        The caller stops waiting after FAST_RETURN_PROBE_TIMEOUT but cannot interrupt this
        method's thread, so implementations should bound their own remote call below that limit
        (for example a server-side statement timeout) to avoid orphaned queries.
        """
        return None

    def get_endpoint_permissions(
        self, config: ConfigType, team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        """Per-endpoint access check. ``{name: None}`` if reachable, ``{name: reason}`` if not. Default = all reachable.

        ``api_version`` follows the `get_schemas` contract."""
        return dict.fromkeys(endpoints)

    @property
    def connection_host_fields(self) -> list[str]:
        """``job_inputs`` fields that determine where stored credentials are sent.

        Changing one of these on an existing source must require the editor to re-enter the
        source's secrets — otherwise an org member could retarget the preserved credential at a
        server they control and exfiltrate it. The update serializer enforces this. ``host`` and
        the SSH tunnel target are handled separately, so sources whose connection target lives in
        a differently named field (e.g. Okta's ``okta_domain``) should list it here."""
        return []

    @property
    def credential_identity_fields(self) -> frozenset[str]:
        """Connection fields that say where the stored credentials connect, and as which account.

        When other sources or products share the credentials row, a change to one of these fields makes a
        new row, so the other users keep their connection. The default is ``connection_host_fields`` plus
        each name in ``GENERIC_IDENTITY_FIELDS`` that the source declares as a form field (at any depth) or
        stores as a config attribute."""
        declared = set(_declared_field_names(self.get_source_config.fields))
        declared |= {config_field.name for config_field in dataclasses.fields(self._config_class)}
        return frozenset(self.connection_host_fields) | (GENERIC_IDENTITY_FIELDS & declared)

    @property
    def integration_id_fields_point_at_integrations(self) -> bool:
        """True when each ``*_integration_id`` field of the inputs holds the id of a core ``Integration`` row.

        The reconcile command checks that each such id points at a row. Override it to False when the source
        keeps its OAuth rows in another model."""
        return True

    @property
    def credential_kind(self) -> str | None:
        """The ``Integration`` kind that holds this source's typed-in credentials, or None when the source has none.

        The default is the kind of the source's OAuth field, else the kebab-case source type. Override it when the
        source has the credential shape of an existing kind (Postgres is ``postgresql``), or when kebab-case splits
        a brand name (MySQL is ``mysql``). The kind is stored data and `facade/credential_kinds.py` freezes it, so
        never change the kind of a released source. A subclass inherits an override, so it must set its own kind."""
        return default_credential_kind(self.source_type, self.get_source_config)

    @property
    def credential_auth_type(self) -> str:
        """The default auth type (``oauth``, ``token`` or ``credentials``) of rows of ``credential_kind``.

        The default comes from the connection fields. It is stored data and `facade/credential_auth_types.py`
        freezes it, so never change it for a released source."""
        # The derivation module imports this module.
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.credential_auth_type import (  # noqa: PLC0415
            derive_credential_auth_type,
        )

        return derive_credential_auth_type(self.get_source_config)

    def has_legacy_oauth_tokens(self, job_inputs: Mapping[str, Any]) -> bool:
        """Check for legacy OAuth tokens without network calls."""
        return False

    def legacy_oauth_keys(self) -> tuple[str, ...]:
        return ()

    def adopt_legacy_oauth(self, job_inputs: Mapping[str, Any]) -> LegacyOAuthGrant | None:
        """Prepare a grant for storage. This method can make network calls and raise LegacyOAuthGrantUnusable.

        None means the inputs hold no legacy OAuth tokens to move into a row.
        """
        return None

    def in_use_oauth_slot(self, job_inputs: Mapping[str, Any]) -> PointerPath | None:
        """Where ``job_inputs`` keep the OAuth pointer (`*_integration_id`) that the sync uses, or None.

        The default walks the form: an OAuth field under a select option or a switch group is in use only when
        that option is selected or the group is on. Override it for a pointer that no form field declares
        (Slack's legacy ``slack_integration_id``), together with ``oauth_pointer_paths``. Raises
        `OAuthPointerShapeError` when the inputs cannot tell which field is in use."""
        return find_in_use_oauth_slot(self.get_source_config.fields, job_inputs)

    def in_use_oauth_pointer(self, job_inputs: Mapping[str, Any]) -> OAuthPointer | None:
        """The OAuth pointer that the sync of these inputs uses, or None. Do not override: override
        ``in_use_oauth_slot``."""
        return pointer_at(job_inputs, self.in_use_oauth_slot(job_inputs))

    @property
    def oauth_pointer_paths(self) -> frozenset[PointerPath]:
        """Every place in ``job_inputs`` that can hold an OAuth pointer, also under options that are not selected."""
        return declared_oauth_pointer_paths(self.get_source_config.fields)

    def is_unreachable_validation_error(self, error: str) -> bool:
        """Whether a ``validate_credentials`` message means only that the host could not be reached
        over the network. The update serializer may then save the change with a warning for a team
        that uses internal hosts, because the API can lack a network path that the workers have. A
        message that reports rejected credentials or a rejected config must return ``False``.
        Default: no message qualifies."""
        return False

    def server_managed_job_input_fields(
        self, incoming_job_inputs: dict[str, Any], existing_job_inputs: dict[str, Any]
    ) -> list[str]:
        """``job_inputs`` fields the client may not set/repoint on update — the server pins them
        to the stored value (or drops them when unset). Used for server-owned markers and pointers
        (Custom's ``auth_oauth2_integration_id``, GitHub's legacy ``repository``). Given both the
        incoming and existing inputs so a source can gate on context. Default: none."""
        return []

    # Top-level ``job_inputs`` keys that hold server-written runtime state, such as a pointer to an
    # uploaded file. They are neither credentials nor settings a person picks, so they stay in
    # ``job_inputs`` when the connection fields move to their own store. Keys that start with
    # ``cdc_`` are runtime state for every source and need no entry here.
    runtime_job_input_keys: frozenset[str] = frozenset()

    # Cap on how many active sources of this type a team may have (``None`` = unlimited). Custom
    # sources are capped; everything else is open. The API enforces this at create.
    max_instances_per_team: int | None = None

    def job_inputs_add_connection_host(
        self, incoming_job_inputs: dict[str, Any], existing_job_inputs: dict[str, Any]
    ) -> bool:
        """Whether an update introduces a new outbound connection host that isn't a named
        ``connection_host_fields`` change — e.g. Custom's target lives inside its manifest. When
        ``True`` the API requires credential re-entry (same exfiltration gate as a host change).
        Default: no such field."""
        return False

    def has_preserved_row_backed_credentials(
        self, source_model: "ExternalDataSource", incoming_job_inputs: dict[str, Any]
    ) -> bool:
        """For sources whose secrets live in a bound row (not ``job_inputs``) — Custom's
        ``CustomOAuth2Integration``: whether the row still holds secrets the editor did NOT re-enter
        on this update. ``has_preserved_credentials`` can't see those, so a host change would still
        redirect the row's injected token. Default: no row-backed credentials."""
        return False

    def get_server_metadata(self, config: ConfigType, team_id: int) -> dict[str, Any]:
        """Version facts probed from the upstream server, which the schema-discovery pass merges
        onto the source's ``connection_metadata``. Distinct from ``get_connection_metadata``, which
        the API calls for direct-query sources only and which returns that mode's connection
        config, so a source that implements one does not implement the other by accident. The keys
        vary per source, so the shape is a dict and not a fixed contract. No-op by default."""
        return {}

    def on_source_created(self, source_model: "ExternalDataSource", team_id: int) -> None:
        """Post-create hook. Custom claims its OAuth2 integration row here. No-op by default."""
        return None

    def cleanup_cdc_resources_on_deletion(self, source: "ExternalDataSource") -> None:
        """Best-effort teardown of CDC resources tied to the source. No-op by default."""
        return None

    def on_source_deleted(self, source_model: "ExternalDataSource") -> None:
        """Best-effort cleanup once the source is soft-deleted, for example of files PostHog stores
        for it. Runs inside the delete's transaction, so work outside the database belongs in
        `transaction.on_commit`. No-op by default."""
        return None

    def has_cleanup_after_sync(self, source_model: "ExternalDataSource") -> bool:
        """Whether `cleanup_after_sync` has work to do after a sync of one of the source's schemas
        completes. Kept cheap and false for most sources, because a true answer adds a step to the
        post-import workflow."""
        return False

    def cleanup_after_sync(self, source_model: "ExternalDataSource", job: "ExternalDataJob") -> None:
        """Runs after `job` completed and its table was loaded, when `has_cleanup_after_sync` said so.
        No-op by default."""
        return None

    def manual_sync_refusal(self, source_model: "ExternalDataSource") -> str | None:
        """Why a user can't start a sync of the source's schemas now, as a message for the user, or None
        when they can. For a source whose inputs can't run a sync yet, such as one that waits for a file."""
        return None

    def uploaded_file_name(self, source_model: "ExternalDataSource") -> str | None:
        """The name of the file the source imports, for a source that imports an uploaded file. None by default."""
        return None


class SourceExtractionNotImplementedError(NotImplementedError):
    """A source class carries no `source_for_pipeline` of its own, so only the base stub is left.

    Reaching this in a sync means the worker runs an older build than the web code that created
    the source: a scaffolded source is only connectable once its implementation ships. Kept
    distinct from a plain `NotImplementedError`, which a source implementation raises for a real
    defect the pipeline must keep reporting.
    """


class SimpleSource(_BaseSource[ConfigType], Generic[ConfigType]):
    """Base class for sources with standard pipeline creation."""

    def source_for_pipeline(self, config: ConfigType, inputs: SourceInputs) -> SourceResponse:
        raise SourceExtractionNotImplementedError(f"{type(self).__name__} does not implement source_for_pipeline")


class ResumableSource(_BaseSource[ConfigType], Generic[ConfigType, ResumableData]):
    """Base class for sources that support resumable full-refresh imports."""

    def resume_covers_run(
        self,
        *,
        incremental_or_append: bool,
        schema_name: str | None = None,
    ) -> bool:
        """Whether this source's resume mechanism covers a run of this shape.

        Only the retry budget reads this. A run it covers gets the resumable allowance, which is much
        larger than the incremental one and far larger than the full-load one, on the grounds that
        each attempt continues rather than restarting. A run it does not cover falls through to the
        ordinary budgets, because extra attempts would each redo the whole read.

        Default True: a REST source paginates the same way whichever sync type it runs. A source
        whose mechanism is narrower than its class — keyset seeking is a full-load path, a specific
        endpoint cannot checkpoint, or a seek gated behind a retry fallback covers almost nothing —
        narrows it here. ``schema_name`` identifies the endpoint when that distinction matters.
        """
        return True

    def source_for_pipeline(
        self, config: ConfigType, resumable_source_manager: ResumableSourceManager[ResumableData], inputs: SourceInputs
    ) -> SourceResponse:
        raise SourceExtractionNotImplementedError(f"{type(self).__name__} does not implement source_for_pipeline")

    @abstractmethod
    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[ResumableData]:
        raise NotImplementedError()


@dataclasses.dataclass
class WebhookCreationResult:
    success: bool
    error: str | None = None
    extra_inputs: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Names of `webhookFields` the user still needs to fill in after creation
    # (e.g. when the source's API doesn't return the signing secret on create).
    # Empty list means the auto-created webhook is fully configured.
    pending_inputs: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class WebhookSyncResult:
    """Outcome of reconciling an existing webhook's events — success plus an optional actionable
    message. Distinct from WebhookCreationResult, which also carries create-only fields."""

    success: bool
    error: str | None = None


@dataclasses.dataclass
class WebhookDeletionResult:
    success: bool
    error: str | None = None


@frozen
class ExternalWebhookInfo:
    """Info about an external webhook on the source (e.g. Stripe webhook endpoint)."""

    exists: bool
    url: str | None = None
    enabled_events: list[str] | None = None
    status: str | None = None
    description: str | None = None
    created_at: str | None = None
    # The vendor API version the endpoint delivers at, for the providers that pin one per
    # endpoint. None means the provider has no such concept or the endpoint carries no pin, in
    # which case the provider renders payloads at the account default and the shape can drift
    # away from the version this source reads.
    api_version: str | None = None
    error: str | None = None


def _serialized_input_has_value(serialized: dict[str, Any] | None) -> bool:
    # A set secret is redacted to `{"secret": True}`, so the marker is the only proof it has a value.
    if not serialized:
        return False
    if serialized.get("secret"):
        return True
    return serialized.get("value") not in (None, "")


class WebhookSource(_BaseSource[ConfigType], Generic[ConfigType]):
    """Base class for sources that support webhook based imports."""

    @property
    @abstractmethod
    def webhook_template(self) -> Optional["HogFunctionTemplateDC"]:
        raise NotImplementedError()

    @abstractmethod
    def get_webhook_source_manager(self, inputs: SourceInputs) -> WebhookSourceManager:
        raise NotImplementedError()

    def webhook_events(self, schema_name: str) -> WebhookEvents | None:
        """How one table's webhook rows fill the event columns, so the table can keep history.

        None when the table has no change time to order its events by, or already keeps one row per event.
        """
        return None

    def create_webhook(
        self, config: ConfigType, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookCreationResult:
        """Create a webhook on the external source pointing to our webhook_url.

        Returns a WebhookCreationResult. If the source doesn't support automatic
        webhook creation, returns a failed result so the user can set it up manually.

        ``api_version`` follows the `get_schemas` contract — webhook management talks to the
        vendor outside sync time, so a pinned source must create/reconcile on its pin (vendor
        webhook payload versions often key off it).
        """
        raise NotImplementedError()

    def webhook_creation_blocked_reason(self, config: ConfigType, team_id: int) -> str | None:
        """Why this connection can never create the provider-side webhook, or ``None``.

        Some connections are known ahead of time to lack the grant `create_webhook` needs — an
        OAuth app installation can only hold permissions the app itself requests, so no amount of
        reconnecting will earn it. Returning a reason lets the UI offer the manual setup steps
        instead of a button whose only outcome is a permission error.

        ``None`` means "not known to be blocked", not "will succeed": it is the answer for every
        credential whose grants can't be introspected (API keys, tokens), so a real denial still
        surfaces from `create_webhook`.
        """
        return None

    def missing_webhook_inputs(self, inputs: dict[str, Any]) -> list[str]:
        """Names of required ``webhookFields`` the hog function has no value for, from its serialized inputs.

        While one is missing the webhook accepts and drops every delivery, unless the signature check is
        bypassed. Override where the provider stores the credential under another input, so a configured
        webhook is not reported.
        """
        if (inputs.get("bypass_signature_check") or {}).get("value"):
            return []
        return [
            field.name
            for field in (self.get_source_config.webhookFields or [])
            if getattr(field, "required", False) and not _serialized_input_has_value(inputs.get(field.name))
        ]

    def get_desired_webhook_events(self, config: ConfigType, eligible_schema_names: list[str]) -> list[str] | None:
        """Events the webhook should subscribe to. ``None`` when the source has no
        provider-side subscription to drift (e.g. Slack); such sources skip reconciliation."""
        return None

    def sync_webhook_events(
        self,
        config: ConfigType,
        webhook_url: str,
        team_id: int,
        eligible_schema_names: list[str],
        api_version: str | None = None,
    ) -> WebhookSyncResult:
        """Reconcile the provider's subscribed events with the selected schemas. No-op default
        for sources without a provider-side subscription; override where one exists (Stripe).
        ``api_version`` follows the `create_webhook` contract."""
        return WebhookSyncResult(success=True)

    def webhook_inputs_updated(
        self, config: ConfigType, webhook_url: str, team_id: int, inputs: dict[str, Any], api_version: str | None = None
    ) -> tuple[bool, str | None]:
        """Called when webhook inputs have been set on the underlying hog function.
        ``api_version`` follows the `create_webhook` contract.

        Returns ``(success, error)``. Implementations that need to call out to the
        external service (e.g. enabling a previously-disabled webhook) should return
        ``(False, message)`` on failure so the API view can surface the error to the
        user instead of silently dropping it.
        """
        return True, None

    @property
    @abstractmethod
    def webhook_resource_map(self) -> dict[str, str]:
        """The schema mapping to use to be stored on the HogFunction for matching incoming webhooks with tables.
        In most cases this will likely just be the table name -> table name. But in the case of Stripe, it's the
        table name mapped to the Stripe object type"""
        raise NotImplementedError()

    def webhook_mapping_key(self, schema_name: str) -> str:
        """The `schema_mapping` key incoming webhooks are routed by for one schema row.

        Defaults to the `webhook_resource_map` translation (schema name -> provider event type).
        Sources whose schema names carry a namespace (e.g. GitHub's `owner/repo.workflow_runs`)
        override this to emit namespace-qualified keys, so two namespaces' rows for the same
        event type don't collide in the mapping."""
        return self.webhook_resource_map.get(schema_name, schema_name)

    def webhook_template_inputs(self, config: ConfigType) -> dict[str, Any]:
        """Extra static `inputs` to persist on the webhook HogFunction beyond `schema_mapping` and
        `source_id`. None by default; GitHub uses it to pin the legacy repository so the template's
        bare-event-key fallback can't route a secondary repo's events into the legacy repo's schema."""
        return {}

    def get_external_webhook_info(
        self, config: ConfigType, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> ExternalWebhookInfo | None:
        """Check the external source for webhook status.

        Returns None if the source doesn't support checking webhook info.
        Sources should override this to query their API (e.g. list Stripe webhook endpoints).
        ``api_version`` follows the `create_webhook` contract.
        """
        return None

    def delete_webhook(
        self, config: ConfigType, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookDeletionResult:
        """Delete the webhook on the external source that matches webhook_url.

        Sources should override this to call their API (e.g. delete Stripe webhook endpoint).
        Returns a WebhookDeletionResult indicating success or failure.
        ``api_version`` follows the `create_webhook` contract.
        """
        return WebhookDeletionResult(success=False, error="This source does not support automatic webhook deletion.")


AnySource = SimpleSource[ConfigType] | ResumableSource[ConfigType, ResumableData] | WebhookSource[ConfigType]
