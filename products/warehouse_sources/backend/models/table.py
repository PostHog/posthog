import os
import csv
import sys
import time
import subprocess
from collections.abc import Iterable
from io import StringIO
from typing import TYPE_CHECKING, Any, NotRequired, Optional, TypedDict, cast
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

import structlog
from clickhouse_driver.errors import ServerException as ClickHouseServerException

from posthog.hogql import ast
from posthog.hogql.constants import HogQLQuerySettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import MODELS_NAMESPACE_TABLE_ERROR, is_reserved_models_name
from posthog.hogql.database.direct_clickhouse_table import DirectClickHouseTable
from posthog.hogql.database.direct_motherduck_table import DirectMotherDuckTable
from posthog.hogql.database.direct_mysql_table import DirectMySQLTable
from posthog.hogql.database.direct_postgres_table import DirectPostgresTable
from posthog.hogql.database.direct_redshift_table import DirectRedshiftTable
from posthog.hogql.database.direct_snowflake_table import DirectSnowflakeTable
from posthog.hogql.database.direct_trino_table import DirectTrinoTable
from posthog.hogql.database.models import (
    DatabaseField,
    DecimalDatabaseField,
    FieldOrTable,
    StructDatabaseField,
    clickhouse_decimal_scale,
)
from posthog.hogql.database.s3_table import (
    DataWarehouseTable as HogQLDataWarehouseTable,
    build_function_call,
    compression_for_url_pattern,
    is_azure_blob_url,
)
from posthog.hogql.escape_sql import (
    backquote_clickhouse_identifier,
    escape_clickhouse_identifier,
    escape_param_clickhouse,
)

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.dataclasses import frozen
from posthog.errors import (
    CORRUPTED_PARQUET_METADATA_MESSAGE,
    INTERNAL_CH_ERROR_USER_MESSAGES,
    S3_ACCESS_DENIED_MESSAGE,
    CHQueryErrorS3AccessDenied,
    QueryErrorCategory,
    classify_query_error,
    wrap_clickhouse_query_error,
)
from posthog.exceptions_capture import capture_exception
from posthog.models.utils import CreatedMetaFields, DeletedMetaFields, UpdatedMetaFields, UUIDTModel, sane_repr
from posthog.schema_enums import DatabaseSerializedFieldType
from posthog.settings import TEST
from posthog.sync import database_sync_to_async

from products.warehouse_sources.backend.file_uploads import HostedUpload, parse_hosted_upload
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.util import (
    CLICKHOUSE_HOGQL_MAPPING,
    LEGACY_CLICKHOUSE_HOGQL_MAPPING,
    STR_TO_HOGQL_MAPPING,
    clean_type,
    reconstruct_ordered_columns,
    remove_named_tuples,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import PARTITION_KEY
from products.warehouse_sources.backend.types import (
    DataWarehouseTableCreatedVia,
    DataWarehouseTableFormat,
    ExternalDataSourceAccessMethod,
)

from .credential import DataWarehouseCredential
from .external_table_definitions import external_tables, get_hogql_column_name_mapping, resolve_external_table_fields

if TYPE_CHECKING:
    from posthog.schema import HogQLQueryModifiers

    from posthog.models import User

    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

SERIALIZED_FIELD_TO_CLICKHOUSE_MAPPING: dict[DatabaseSerializedFieldType, str] = {
    DatabaseSerializedFieldType.INTEGER: "Int64",
    DatabaseSerializedFieldType.FLOAT: "Float64",
    DatabaseSerializedFieldType.DECIMAL: "Decimal",
    DatabaseSerializedFieldType.STRING: "String",
    DatabaseSerializedFieldType.DATETIME: "DateTime64",
    DatabaseSerializedFieldType.DATE: "Date",
    DatabaseSerializedFieldType.BOOLEAN: "Bool",
    DatabaseSerializedFieldType.ARRAY: "Array",
    DatabaseSerializedFieldType.JSON: "Map",
}

ExtractErrors = {
    "The AWS Access Key Id you provided does not exist": "The Access Key you provided does not exist",
    "Access Denied: while reading key:": S3_ACCESS_DENIED_MESSAGE,
    # A HEAD request has no response body, so S3's denial reaches ClickHouse without "Access Denied".
    "Failed to get object info: No response body.. HTTP response code: 403": S3_ACCESS_DENIED_MESSAGE,
    # Same HEAD-request shape as the 403 above, but for a key that isn't there at all.
    "Failed to get object info: No response body.. HTTP response code: 404": "The provided file doesn't exist in the bucket. Check the files URL pattern, then try again.",
    # DeltaLake-kernel object_store errors (Delta-format tables, e.g. all warehouse_sources synced
    # tables) use a different vocabulary than ClickHouse's native S3 errors above.
    "The operation lacked the necessary privileges to complete": "Access was denied when reading the provided file",
    "Could not list objects in bucket": "Access was denied to the provided bucket. Check that the provided credentials can list this bucket (s3:ListBucket), then try again.",
    "file is empty": "The provided file contains no data",
    "The specified key does not exist": "The provided file doesn't exist in the bucket",
    "The specified blob does not exist": "The file in your files URL doesn't exist in the container. Check the container name and file path, then try again.",
    # ClickHouse names the format in this message (CSV, CSVWithNames, Parquet, ...), so match the shared tail.
    "there are no files with provided path in S3 or all files are empty": "No files match your Files URL pattern, or all the matching files are empty. Check the folder path and wildcards, then try again.",
    "Bucket or key name are invalid in S3 URI": "The provided file or bucket doesn't exist",
    "S3 exception: `NoSuchBucket`, message: 'The specified bucket does not exist.'": "The provided bucket doesn't exist",
    "Either the file is corrupted or this is not a parquet file": "The provided file is not in Parquet format",
    "deserialize thrift": CORRUPTED_PARQUET_METADATA_MESSAGE,
    "Failed to parse Parquet Thrift metadata": CORRUPTED_PARQUET_METADATA_MESSAGE,
    "Rows have different amount of values": "The provided file has rows with different amount of values",
    "The operation is not valid for the object's storage class": "Some files in the bucket are archived (e.g. Glacier or S3 Intelligent-Tiering archive). Restore them to Standard storage or narrow the URL pattern to exclude archived files.",
    # TOO_MANY_REDIRECTS, raised when the URL pattern points at something that answers with a
    # redirect (a website endpoint, a share link) instead of the object itself.
    "Too many redirects": "The files URL redirected too many times, so PostHog couldn't read it. Check that the URL points straight at your bucket rather than at a share or website link, then try again.",
    # UNKNOWN_IDENTIFIER. A column the table still expects is gone from the files, most often the
    # incremental field of a source whose upstream schema changed.
    "Unknown expression or function identifier": "A column PostHog expected isn't in your files any more. Refresh the table schema, then check the fields the sync is set to read.",
}


def raw_error_message(err: Exception) -> str:
    """The engine's own message text, whichever engine raised it.

    ClickHouse errors carry it on `.message`, which `wrap_clickhouse_query_error` may rewrite, so
    the raw attribute is read before any wrapping. chdb runs out of process and `run_chdb_query`
    re-raises its stderr as a RuntimeError, so there the message is just `str(err)`.
    """
    if isinstance(err, CHQueryErrorS3AccessDenied) and err.raw_message is not None:
        return err.raw_message
    if isinstance(err, ClickHouseServerException) and err.message is not None:
        return err.message
    return str(err)


def classify_warehouse_read_error(err: Exception) -> str | None:
    """The user-facing message for a read failure that the customer's files, bucket or
    configuration caused, or None when nothing recognizes the error.

    Both engines read the same objects and report the same conditions, so one lookup over
    `ExtractErrors` serves the chdb path and the ClickHouse path. A None is what sends an error to
    tracking, so a needle belongs here only when the customer can act on the result.
    """
    message = raw_error_message(err)
    for needle, user_facing_message in ExtractErrors.items():
        if needle in message:
            return user_facing_message
    return None


def is_expected_warehouse_read_error(err: Exception) -> bool:
    """Whether a read failure is already understood, so reporting it adds nothing.

    Two kinds qualify. The first is a cause the customer owns, which
    `classify_warehouse_read_error` turns into an actionable message that the caller surfaces
    instead. The second is a known-transient object-store blip, which the caller retries and which
    `TransientObjectStoreError` already keeps out of tracking at the Temporal boundary. An
    unrecognized error is neither, and must still reach error tracking so a real defect stays
    visible.
    """
    if classify_warehouse_read_error(err) is not None:
        return True

    # Deferred: pipelines.core.delta.errors pulls in posthog.temporal.common.errors ->
    # temporalio, which must stay off django.setup(), where this model loads in every process.
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (  # noqa: PLC0415
        TRANSIENT_OBJECT_STORE_ERRORS,
    )

    message = raw_error_message(err)
    return any(needle in message for needle in TRANSIENT_OBJECT_STORE_ERRORS)


type DataWarehouseTableColumn = str | dict[str, Any]
type DataWarehouseTableColumns = dict[str, DataWarehouseTableColumn]


class DataWarehouseTableIntrospectedColumn(TypedDict):
    hogql: str
    clickhouse: str
    valid: NotRequired[bool]


type DataWarehouseTableIntrospectedColumns = dict[str, DataWarehouseTableIntrospectedColumn]


class _S3Credentials(TypedDict):
    access_key: str | None
    access_secret: str | None
    credential_required: bool


# Internal plumbing columns added during sync, hidden from the HogQL catalog (see hogql_definition)
# and never user-facing.
HIDDEN_COLUMNS: frozenset[str] = frozenset({"_dlt_id", "_dlt_load_id", "_ph_debug", PARTITION_KEY})

# Capture and layout bookkeeping that a history table carries next to its validity columns and `_ph_deleted`,
# which already tell a reader when a version held and whether it is a delete. The names mirror the
# constants in `cdc/batcher.py`, which this module does not import because that pulls in pyarrow.
HISTORY_HIDDEN_COLUMNS: frozenset[str] = frozenset(
    {"_ph_cdc_op", "_ph_cdc_seq", "_ph_cdc_change_seq", "_ph_cdc_timestamp", "_ph_deleted_at", "_ph_history_partition"}
)
# Set in `options` when the sync registers a table as a schema's history table. Column names cannot
# tell the two apart, because a source table can have its own `valid_from` and `valid_to` columns.
HISTORY_TABLE_OPTION = "history_table"
# Set in `options` when the sync creates a history table named `<table>_history` with the validity
# columns `_ph_valid_from` / `_ph_valid_to`. A history table without it is older and keeps `_cdc`,
# `valid_from` and `valid_to`.
HISTORY_NAMING_OPTION = "history_naming"
PH_HISTORY_NAMING = "ph_validity"


# Characters that carry quoting meaning once a column name is written into SQL. The structure
# builder escapes them already, so this is a second layer: it keeps such a name out of the other
# sinks that read this column store, not all of which escape as thoroughly (for example
# _quote_identifier in the ClickHouse source connector doubles backticks but not backslashes).
# These names are addressable from HogQL, which escapes them correctly, so this rejects on the
# storage risk rather than on usability.
REJECTED_COLUMN_NAME_CHARACTERS: frozenset[str] = frozenset("`\\\r\n\0")

# chdb has no query timeout, and a stalled S3 read can wedge a web worker indefinitely
# (each request also pins ~300MB of RSS for the embedded ClickHouse). Running it in a
# subprocess lets us kill it and degrade to the ClickHouse-cluster fallback.
CHDB_QUERY_TIMEOUT_SECONDS = 30.0

# The table size at which build_function_call switches from s3() to s3Cluster(), restated here
# because it is not exported. A table at or above it is read across the cluster for a reason, so
# the single embedded chdb process has no chance of reading it inside the budget above.
S3_CLUSTER_TABLE_SIZE_MIB = 1024

# ClickHouse's Hive-style partition inference guesses a type per partition-folder value it
# samples (e.g. our internal `_ph_partition_key`), independently of the physical column type.
# A table whose partition granularity changed over time (see repartition.py's tiering from
# week -> hour) mixes value shapes across folders — e.g. an hour-tier "2017-06-30T05" next to
# older week-tier folders — and CH can misclassify the column as Date, then fail to parse it.
# HogQLGlobalSettings.use_hive_partitioning disables this for the normal HogQL query path; the
# raw ClickHouse queries below bypass that path and must opt out the same way.
DISABLE_HIVE_PARTITIONING_SETTINGS: dict[str, int] = {"use_hive_partitioning": 0}

# Formats whose structure carries the element names of a nested Tuple. JSONEachRow matches a nested
# object's keys to those names, so a nameless Tuple inside an Array makes ClickHouse expect a
# positional array instead, and every read of the table raises code 27 even when the query never
# mentions that column.
#
# Parquet-backed formats keep the nameless Tuple on purpose, which is what the names were stripped
# for in the first place (ClickHouse/ClickHouse#37594, still open). Their reader looks the nested
# fields up by name once the structure names them, so a nested field that the files renamed, or a
# glob over files whose nested schemas disagree, returns an empty array for every row that carries
# the other name. A nameless Tuple matches by position and still returns that data. Every synced
# source writes Delta, and its files keep the field names they had when they were written, so that
# drift is normal there and unreachable for JSON.
STRUCTURE_KEEPS_TUPLE_ELEMENT_NAMES: frozenset[str] = frozenset({DataWarehouseTableFormat.JSON})


# Introspection keeps ClickHouse's default schema inference, which samples as little as the first
# file and therefore misses a nested key that only later files carry. The `union` mode finds those
# keys, but it reads the head of every object the pattern matches, and introspection runs inside the
# POST that creates or refreshes a table. A table whose pattern spans many objects cannot finish that
# in the time a request has, so the mode belongs on a path that is not a request. Until then the
# narrow sample stays, and a column the sample missed is reachable by retyping it to String and
# reading it with JSONExtract.
def chdb_set_statements(describe_settings: dict[str, str | int]) -> str:
    """Render settings as SET statements to prefix a chdb query with.

    `chdb.query` takes only SQL text, so query-level settings such as the CSV double-quote
    flag can only travel inside the statement; a SET prefix applies them to every statement
    that follows without splicing a SETTINGS clause into each one.
    """
    return "".join(
        f"SET {name} = {escape_param_clickhouse(value) if isinstance(value, str) else int(value)}; "
        for name, value in describe_settings.items()
    )


_CHDB_SUBPROCESS_SCRIPT = """
import sys

try:
    import chdb

    result = chdb.query(sys.stdin.read(), output_format="CSV")
except Exception as e:
    sys.stderr.write(str(e))
    sys.exit(1)

sys.stdout.write(str(result))
"""

# chdb loads its engine with RTLD_DEEPBIND and passes every pointer its bundled jemalloc does not
# own to glibc free(). When LD_PRELOAD puts another jemalloc under the interpreter, the interpreter's
# heap belongs to that jemalloc, so glibc aborts the chdb import. MALLOC_CONF carries the tuning for
# that preloaded jemalloc.
_CHDB_SUBPROCESS_EXCLUDED_ENV_VARS = frozenset({"LD_PRELOAD", "MALLOC_CONF"})

# The pod authenticates to AWS through its service account token and never needs the instance
# metadata service. Turning it off keeps the AWS SDK inside chdb from asking that service for
# credentials when a read carries none.
_CHDB_SUBPROCESS_FORCED_ENV_VARS = {"AWS_EC2_METADATA_DISABLED": "true"}

# The deployment sets the egress proxy in the uppercase variables, and chdb reads only the lowercase
# ones. Without a lowercase copy, chdb connects directly and its reads skip the proxy's address checks.
_CHDB_SUBPROCESS_PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")

# A table's URL is customer input, and URL validation only sees the first host. The S3 client follows
# redirects by default, so a URL that passes validation can send chdb to an internal address. The
# ClickHouse cluster checks every hop against remote_url_allow_hosts. chdb has no such list, so it
# follows no redirect, and a URL that needs one fails over to the cluster.
_CHDB_GUARD_SETTINGS: dict[str, str | int] = {"s3_max_redirects": 0, "s3_retry_attempts": 0}


def run_chdb_query(query: str, timeout: float = CHDB_QUERY_TIMEOUT_SECONDS) -> str:
    # The query is passed over stdin because it embeds S3 credentials — argv is world-readable.
    # Errors are re-raised as RuntimeError with chdb's message preserved so callers'
    # error classification (e.g. _is_suppressed_chdb_error) behaves as if chdb ran in-process.
    try:
        process = subprocess.run(
            [sys.executable, "-c", _CHDB_SUBPROCESS_SCRIPT],
            input=chdb_set_statements(_CHDB_GUARD_SETTINGS) + query,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={
                **{name: value for name, value in os.environ.items() if name not in _CHDB_SUBPROCESS_EXCLUDED_ENV_VARS},
                **{name.lower(): os.environ[name] for name in _CHDB_SUBPROCESS_PROXY_ENV_VARS if name in os.environ},
                **_CHDB_SUBPROCESS_FORCED_ENV_VARS,
            },
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"chdb query timed out after {timeout}s")

    if process.returncode != 0:
        raise RuntimeError(process.stderr.strip() or f"chdb subprocess exited with code {process.returncode}")

    return process.stdout


class DataWarehouseTableQuerySet(models.QuerySet["DataWarehouseTable"]):
    def queryable(self) -> "DataWarehouseTableQuerySet":
        # A table you can actually query: not soft-deleted, and not orphaned by a soft-deleted source.
        return self.exclude(deleted=True).exclude(external_data_source__deleted=True)


# `Manager.from_queryset(...)` can't be used as a base class here because it also overrides
# `get_queryset()` — mypy/django-stubs can't model that dynamic base. Wire the queryset class in
# manually instead so `objects.queryable()` and the eager-loading `get_queryset()` both work.
class DataWarehouseTableManager(models.Manager["DataWarehouseTable"]):
    _queryset_class = DataWarehouseTableQuerySet

    def get_queryset(self) -> DataWarehouseTableQuerySet:
        return cast(
            DataWarehouseTableQuerySet,
            super()
            .get_queryset()
            .select_related("created_by", "external_data_source")
            .prefetch_related("externaldataschema_set"),
        )

    def queryable(self) -> DataWarehouseTableQuerySet:
        return self.get_queryset().queryable()


def get_hogql_field_for_column(
    column_name: str,
    column_definition: dict[str, Any] | str,
    clickhouse_type: str,
    is_nullable: bool,
) -> DatabaseField:
    if isinstance(column_definition, dict) and column_definition.get("hogql") == "StructDatabaseField":
        child_fields: dict[str, DatabaseField] = {}
        nested_definitions = column_definition.get("fields")
        if isinstance(nested_definitions, dict):
            for nested_name, nested_definition in nested_definitions.items():
                if not isinstance(nested_definition, dict):
                    continue

                nested_clickhouse_type = str(nested_definition.get("clickhouse", "String"))
                nested_is_nullable = False
                if nested_clickhouse_type.startswith("Nullable("):
                    nested_clickhouse_type = nested_clickhouse_type.replace("Nullable(", "")[:-1]
                    nested_is_nullable = True

                child_fields[nested_name] = get_hogql_field_for_column(
                    nested_name,
                    nested_definition,
                    nested_clickhouse_type,
                    nested_is_nullable,
                )

        return StructDatabaseField(name=column_name, nullable=is_nullable, fields=child_fields)

    # Support for 'old' style columns
    if isinstance(column_definition, str):
        hogql_type_str = clickhouse_type.partition("(")[0]
        field = LEGACY_CLICKHOUSE_HOGQL_MAPPING[hogql_type_str](name=column_name, nullable=is_nullable)
    else:
        field = STR_TO_HOGQL_MAPPING.get(
            str(column_definition.get("hogql", "UnknownDatabaseField")),
            STR_TO_HOGQL_MAPPING["UnknownDatabaseField"],
        )(name=column_name, nullable=is_nullable)
    if isinstance(field, DecimalDatabaseField):
        field.scale = clickhouse_decimal_scale(clickhouse_type)
    return field


def hogql_fields_and_structure_for_columns(
    columns: dict[str, Any],
    modifiers: Optional["HogQLQueryModifiers"] = None,
    column_order: list[str] | None = None,
    keep_tuple_element_names: bool = False,
) -> tuple[dict[str, FieldOrTable], list[str]]:
    """Shared columns → HogQL fields mapping for warehouse and direct virtual tables.

    Structure entries (the S3 table-function column spec) are only meaningful for S3-backed
    tables; direct virtual tables ignore them. ``column_order`` restores the SELECT order the
    jsonb column store drops (see ``reconstruct_ordered_columns``); omit it for column dicts
    whose insertion order is already meaningful.

    ``keep_tuple_element_names`` decides how a nested ``Tuple`` reaches the structure, and only
    ``STRUCTURE_KEEPS_TUPLE_ELEMENT_NAMES`` formats may set it. See that constant for why the two
    answers differ by format.
    """
    fields: dict[str, FieldOrTable] = {}
    structure = []
    for column, type in reconstruct_ordered_columns(columns, column_order):
        # Support for 'old' style columns
        if isinstance(type, str):
            clickhouse_type = type
        else:
            clickhouse_type = type["clickhouse"]

        is_nullable = False

        if clickhouse_type.startswith("Nullable("):
            clickhouse_type = clickhouse_type.replace("Nullable(", "")[:-1]
            is_nullable = True

        if not keep_tuple_element_names and clickhouse_type.startswith("Array("):
            clickhouse_type = remove_named_tuples(clickhouse_type)

        if isinstance(type, dict):
            column_invalid = not type.get("valid", True)
        else:
            column_invalid = False

        if not column_invalid or (modifiers is not None and modifiers.s3TableUseInvalidColumns):
            # ClickHouse re-parses this string with its column-declaration parser, so an unescaped
            # backtick closes the identifier and the rest of the name is read as more declaration
            # syntax, up to DEFAULT expressions that run server-side.
            quoted_column = backquote_clickhouse_identifier(column)
            if is_nullable:
                structure.append(f"{quoted_column} Nullable({clickhouse_type})")
            else:
                structure.append(f"{quoted_column} {clickhouse_type}")

        fields[column] = get_hogql_field_for_column(column, type, clickhouse_type, is_nullable)

    return fields, structure


@frozen
class _TableMaskState:
    masked_exact: set[str]
    masked_unmapped: set[str]
    pending_masked_exact: set[str]
    pending_masked_unmapped: set[str]

    @property
    def masked(self) -> set[str]:
        return self.masked_exact | self.masked_unmapped

    @property
    def pending_masked(self) -> set[str]:
        return self.pending_masked_exact | self.pending_masked_unmapped

    def is_pending_masked(self, column_name: str) -> bool:
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
            is_storage_column_masked,
        )

        return is_storage_column_masked(column_name, self.pending_masked_exact, self.pending_masked_unmapped)

    def is_masked_or_pending(self, column_name: str) -> bool:
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
            is_storage_column_masked,
        )

        return is_storage_column_masked(
            column_name, self.pending_masked_exact, self.pending_masked_unmapped
        ) or is_storage_column_masked(column_name, self.masked_exact, self.masked_unmapped)


@frozen
class _OwningSchemaProjectionRow:
    enabled_columns: list[str] | None
    masked_columns: list[str] | None
    sync_type_config: dict[str, Any]
    is_deleted: bool


class DataWarehouseTable(CreatedMetaFields, UpdatedMetaFields, UUIDTModel, DeletedMetaFields):
    # loading external_data_source and credentials is easily N+1,
    # so we have a custom object manager meaning people can't forget to load them
    # this also means we _always_ have two joins whenever we load tables
    objects = DataWarehouseTableManager()

    # Use if it's certain externaldataschemas aren't needed
    raw_objects = DataWarehouseTableQuerySet.as_manager()

    # Kept on the model so the nested names stay unchanged.
    TableFormat = DataWarehouseTableFormat
    CreatedVia = DataWarehouseTableCreatedVia

    name = models.CharField(max_length=128)
    format = models.CharField(max_length=128, choices=TableFormat.choices)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")

    url_pattern = models.CharField(max_length=500)
    queryable_folder = models.CharField(max_length=500, null=True, blank=True)
    credential = models.ForeignKey(DataWarehouseCredential, on_delete=models.CASCADE, null=True, blank=True)

    external_data_source = models.ForeignKey("ExternalDataSource", on_delete=models.CASCADE, null=True, blank=True)

    # Where this table came from — the request surface for user-created tables, or the internal
    # path that built it. Derived server-side (never taken from the request body) so a client can't
    # self-label. NULL on rows created before this field existed.
    created_via = models.CharField(max_length=20, choices=CreatedVia.choices, null=True, blank=True)

    columns = models.JSONField(
        default=dict,
        null=True,
        blank=True,
        help_text="Dict of all columns with Clickhouse type (including Nullable())",
    )
    # Postgres jsonb does not preserve `columns` key order, so this records the physical column
    # order captured at write time (for materialized-view backing tables, the view's SELECT order).
    # Null on rows saved before this field existed and on non-materialized tables (they fall back
    # to jsonb key order). Internal only, not exposed through the API.
    column_order = models.JSONField(
        default=None,
        null=True,
        blank=True,
        help_text="Ordered column names capturing physical/SELECT order (columns jsonb loses key order). Not user-facing.",
    )

    options = models.JSONField(default=dict, blank=True)

    row_count = models.BigIntegerField(null=True, help_text="How many rows are currently synced in this table")
    size_in_s3_mib = models.FloatField(null=True, help_text="The object size in S3 for this table in MiB")

    __repr__ = sane_repr("name")

    class Meta:
        db_table = "posthog_datawarehousetable"
        indexes = [
            # The HogQL database build reads a team's live tables ordered by created_at DESC on
            # every query. ~Q(deleted=True) compiles to the same SQL as .exclude(deleted=True),
            # so the planner matches the partial predicate without proving implication.
            models.Index(
                fields=["team_id", "-created_at"],
                name="dwtable_team_live_created",
                condition=~models.Q(deleted=True),
            )
        ]

    def save(self, *args: Any, internally_computed_url_pattern: bool = False, **kwargs: Any) -> None:
        self._validate_models_namespace()
        if not internally_computed_url_pattern:
            self._reject_client_supplied_url_pattern_change(kwargs.get("update_fields"))
        super().save(*args, **kwargs)

    def clean(self) -> None:
        # Django admin's changeform validates via full_clean() (form.is_valid() -> clean()) before
        # ModelAdmin.save_model() ever calls save() - and unlike DRF's perform_update, save_model
        # doesn't translate a save()-raised ValidationError into a form error, so it would surface
        # as an unhandled 500. Running the same check here lets admin catch it as a normal field
        # error. save()'s check stays the enforcement of record for every other caller (DRF, a
        # management command, a future endpoint), since nothing but ModelForm calls full_clean().
        super().clean()
        self._validate_models_namespace()
        self._reject_client_supplied_url_pattern_change(update_fields=None)

    def _validate_models_namespace(self) -> None:
        # A materialized model stores its rows in a private backing table that has the model's name.
        # The HogQL schema never exposes that table, so it does not claim the namespace.
        if self.created_via == self.CreatedVia.MATERIALIZED_VIEW:
            return
        if not is_reserved_models_name(self.name):
            return
        source = self.external_data_source
        if source is not None and source.access_method == ExternalDataSourceAccessMethod.DIRECT:
            return
        # A table saved with this name before the reservation existed must stay editable and deletable.
        # soft_delete() calls save(), so rejecting an unchanged name would leave the table stuck.
        if not self._state.adding and type(self).raw_objects.filter(pk=self.pk, name=self.name).exists():
            return
        raise ValidationError({"name": MODELS_NAMESPACE_TABLE_ERROR})

    def _reject_client_supplied_url_pattern_change(self, update_fields: Iterable[str] | None) -> None:
        """Block a url_pattern change on a table with no credential, unless the caller declares the
        new value was computed by PostHog's own code rather than taken from request input.

        A table with no credential is read by ClickHouse under the cluster's own S3 role rather than
        a key the team supplied, so its url_pattern is only safe because PostHog chose it. Pipeline
        syncs, saved-query materialization, and the direct-connection upsert helpers all legitimately
        rewrite this field on such tables using values they compute themselves; those call
        ``save(internally_computed_url_pattern=True)`` to say so. Every other caller, present or
        future, is refused by default rather than trusted to have remembered a check elsewhere.
        """
        if self._state.adding:
            return
        if update_fields is not None and "url_pattern" not in update_fields:
            return
        prior = type(self).raw_objects.filter(pk=self.pk).values_list("credential_id", "url_pattern").first()
        if prior is None:
            return
        prior_credential_id, prior_url_pattern = prior
        if prior_credential_id is None and prior_url_pattern != self.url_pattern:
            raise ValidationError(
                "This table has no credential, so its URL is only safe because PostHog set it. "
                "Add an access key and secret before pointing it at a different location."
            )

    @property
    def name_chain(self) -> list[str]:
        return self.name.split(".")

    @property
    def csv_allow_double_quotes(self) -> bool | None:
        return self.options.get("csv_allow_double_quotes")

    @property
    def hosted_upload(self) -> HostedUpload | None:
        """The file this team uploaded that a credential-less table reads in place, if it reads one."""
        if self.credential_id is not None:
            return None
        return parse_hosted_upload(self.team_id, self.url_pattern or "")

    @property
    def team_credential(self) -> DataWarehouseCredential | None:
        """The table's credential, or None when the row points at a credential of another team.

        The foreign key alone does not hold the two teams equal."""
        credential = self.credential
        if credential is None or credential.team_id != self.team_id:
            return None
        return credential

    def _s3_credentials(self) -> _S3Credentials:
        credential = self.team_credential
        return _S3Credentials(
            access_key=credential.access_key if credential else None,
            access_secret=credential.access_secret if credential else None,
            credential_required=self.credential_id is not None,
        )

    def adopt_into_source(self, source: "ExternalDataSource") -> list[str]:
        """Make a self-managed table one that `source` syncs. Returns the fields this changed.

        The caller saves these fields together with the new `url_pattern` and `format`: the
        customer's key can't read PostHog's bucket, and PostHog's key can't read the customer's, so
        a row that has only some of these changes can't be read at all. The row id and the name stay,
        so joins, views and saved queries that refer to the table keep working.
        """
        self.external_data_source = source
        self.credential = None
        # A CSV setting for the customer's files. The table now reads Parquet files PostHog wrote.
        self.options = {key: value for key, value in (self.options or {}).items() if key != "csv_allow_double_quotes"}
        return ["external_data_source", "credential", "options"]

    def soft_delete(self, *, delete_joins: bool = True):
        from products.data_tools.backend.models.join import DataWarehouseJoin

        if delete_joins:
            for join in DataWarehouseJoin.objects.filter(
                Q(team_id=self.team.pk) & (Q(source_table_name=self.name) | Q(joining_table_name=self.name))
            ).exclude(deleted=True):
                join.soft_delete()

        self.deleted = True
        self.deleted_at = timezone.now()
        self.save()

    def table_name_without_prefix(self) -> str:
        if self.external_data_source is not None and self.external_data_source.prefix is not None:
            prefix = self.external_data_source.prefix
        else:
            prefix = ""
        return self.name[len(prefix) :]

    @property
    def is_history_table(self) -> bool:
        return (self.options or {}).get(HISTORY_TABLE_OPTION) is True

    def mark_as_history_table(self, *, ph_naming: bool = False) -> None:
        self.options = {
            **(self.options or {}),
            HISTORY_TABLE_OPTION: True,
            **({HISTORY_NAMING_OPTION: PH_HISTORY_NAMING} if ph_naming else {}),
        }

    @property
    def has_ph_history_naming(self) -> bool:
        return (self.options or {}).get(HISTORY_NAMING_OPTION) == PH_HISTORY_NAMING

    def hidden_columns(self) -> frozenset[str]:
        """The plumbing columns to keep out of the catalog for this table."""
        if self.is_history_table:
            return HIDDEN_COLUMNS | HISTORY_HIDDEN_COLUMNS
        return HIDDEN_COLUMNS

    def get_user_facing_columns(self, *, raw_names: bool = False) -> list[dict[str, Any]]:
        """Synced columns as `[{name, data_type, is_nullable}]`, skipping internal plumbing columns.

        Reads the universal `columns` store (populated after every sync for every source type), so it
        works for REST sources (Stripe, Hubspot, …) too — unlike the SQL-only
        `ExternalDataSchema.schema_metadata`. Handles both the dict (`{"clickhouse": ...}`) and the
        legacy plain-string column shapes.

        Curated sources (Stripe, etc.) rename or wrap some raw columns when exposing them via HogQL
        (`created` -> `created_at`, `customer` -> `customer_id`), so `name` is the HogQL-visible name
        callers surface to users and the AI agent — not the raw synced column. Pass `raw_names=True`
        when the caller configures sync-side projection or masking, which match raw physical names.
        To recover the raw -> visible mapping (e.g. to match canonical descriptions keyed by raw name),
        call `get_hogql_column_name_mapping(self.table_name_without_prefix())` directly.
        """
        hogql_by_raw = {} if raw_names else get_hogql_column_name_mapping(self.table_name_without_prefix())
        hidden = self.hidden_columns()
        result: list[dict[str, Any]] = []
        for name, definition in (self.columns or {}).items():
            if name in hidden:
                continue
            if isinstance(definition, dict):
                clickhouse_type = definition.get("clickhouse") or definition.get("hogql") or ""
            else:
                clickhouse_type = definition or ""
            result.append(
                {
                    "name": hogql_by_raw.get(name, name),
                    "data_type": clean_type(clickhouse_type) if clickhouse_type else "unknown",
                    "is_nullable": "Nullable(" in clickhouse_type,
                }
            )
        return result

    def validate_column_type(
        self,
        column_key: str,
        *,
        user: Optional["User"] = None,
        bypass_warehouse_access_control: bool = False,
    ) -> bool:
        from posthog.hogql.query import execute_hogql_query

        columns = self.columns or {}
        if column_key not in columns:
            raise Exception(f"Column {column_key} does not exist on table: {self.name}")

        try:
            query = ast.SelectQuery(
                select=[ast.Call(name="count", args=[ast.Field(chain=[column_key])])],
                select_from=ast.JoinExpr(table=ast.Field(chain=[self.name])),
            )

            # Deferred: posthog.schema (the pydantic models) stays off django.setup(),
            # where this model loads in every process.
            from posthog.schema import HogQLQueryModifiers  # noqa: PLC0415

            tag_queries(product=Product.WAREHOUSE, feature=Feature.QUERY)
            execute_hogql_query(
                query,
                self.team,
                modifiers=HogQLQueryModifiers(s3TableUseInvalidColumns=True),
                user=user,
                bypass_warehouse_access_control=bypass_warehouse_access_control,
            )
            return True
        except:
            return False

    # chdb failures the ClickHouse fallback below handles on its own. Capturing them sends one
    # exception per affected read to error tracking, where nothing is actionable, because the read
    # still returns. The fallback keeps its own capture, so a genuine failure is still reported.
    _SUPPRESSED_CHDB_ERROR_SUBSTRINGS = (
        "unsupported deltalake type: timestamp_ntz",
        # A source added a column mid-stream, so the parquet parts under one table disagree on
        # column count. ClickHouse reads the same files fine; only chdb refuses the mixed set.
        "reading from files with different schema is not possible",
        # CHDB_QUERY_TIMEOUT_SECONDS is a deliberate budget, not a promise the read fits in it, so
        # a dataset that outgrows the budget reports the size of the customer's table rather than
        # a fault. get_count keeps the largest tables off chdb for the same reason.
        "chdb query timed out after",
        # chdb follows no redirect (see _CHDB_GUARD_SETTINGS), so a URL that needs one, such as a
        # path-style URL on the wrong region, is read by the cluster, which checks every hop.
        "too many redirects",
    )
    # chdb 4 links delta-kernel only in its Linux wheels, so macOS dev boxes have no deltaLake().
    # On Linux the same error means the engine lost Delta support and has to reach error tracking.
    _MACOS_ONLY_SUPPRESSED_CHDB_ERROR_SUBSTRING = "unknown table function deltalake"

    def _is_suppressed_chdb_error(self, err: Exception) -> bool:
        if not isinstance(err, RuntimeError):
            return False
        message = str(err).lower()
        if sys.platform == "darwin" and self._MACOS_ONLY_SUPPRESSED_CHDB_ERROR_SUBSTRING in message:
            return True
        return any(substring in message for substring in self._SUPPRESSED_CHDB_ERROR_SUBSTRINGS)

    def _capture_unexpected_chdb_error(self, err: Exception) -> None:
        """Report a chdb failure only when the ClickHouse fallback does not already answer it.

        Both chdb call sites fall back to the cluster, so a failure the fallback absorbs costs the
        user nothing, and a failure the customer owns is surfaced by the fallback with an
        actionable message instead. Reporting either one buries the failures that need a person.
        An unrecognized failure still reports, which is what keeps a chdb-side regression visible.
        """
        if self._is_suppressed_chdb_error(err) or is_expected_warehouse_read_error(err):
            structlog.get_logger(__name__).debug("chdb read failed, reading through ClickHouse", exc_info=err)
            return
        capture_exception(err)

    def set_columns(self, columns: dict[str, Any]) -> None:
        """Assign ``columns`` and record its order together.

        The single chokepoint for persisting columns: the caller passes an ordered dict (DESCRIBE /
        SELECT order), and both the jsonb payload and the ordered names are set here so they can
        never drift. Never assign ``self.columns`` directly at a persist site.
        """
        self.columns = columns
        self.column_order = list(columns.keys())

    def _nested_object_column_type(self, described_type: str) -> str:
        """The type to store for a described column, as JSON where a key list would go stale.

        Inference describes a JSON object as a named Tuple of the keys its sample held, and that Tuple becomes the
        `structure` of every read, so a key outside the sample is unreadable. The JSON type carries no key list.
        An array of objects and a Parquet-backed format keep the Tuple, which reads correctly and types each field.
        """
        if self.format != DataWarehouseTableFormat.JSON or clean_type(described_type) != "Tuple":
            return described_type
        return "JSON"

    def _describe_settings(self) -> dict[str, str | int]:
        settings: dict[str, str | int] = {**DISABLE_HIVE_PARTITIONING_SETTINGS}
        if self._is_csv_format() and self.csv_allow_double_quotes is not None:
            settings["format_csv_allow_double_quotes"] = 1 if self.csv_allow_double_quotes else 0
        return settings

    def _chdb_may_read(self, read_format: str) -> bool:
        """Whether the embedded engine may run this read, given the format it reads the URL with.

        deltaLake() reads through delta-kernel's own HTTP client, which s3_max_redirects does not
        govern, so chdb cannot stop it from following a redirect. A table with a credential reads a
        URL the team supplied, so its Delta reads go to the cluster, which checks every hop against
        remote_url_allow_hosts. A table without a credential reads a URL that PostHog built.
        """
        # chdb's Azure client ignores the egress proxy and connects directly.
        if is_azure_blob_url(self.url_pattern):
            return False
        return read_format != DataWarehouseTableFormat.Delta or self.credential_id is None

    def _chdb_compression(self, read_format: str) -> str | None:
        compression = compression_for_url_pattern(self.url_pattern)
        # A wrong codec fails a Parquet read, which falls back to the cluster, but a CSV or JSON read
        # can infer a wrong schema instead.
        if compression is None and read_format == DataWarehouseTableFormat.Parquet:
            return "none"
        return compression

    def _describe_with_chdb(
        self, read_format: str, compression: str, describe_settings: dict[str, str | int]
    ) -> list[tuple[str, ...]] | None:
        """The DESCRIBE rows read by the embedded engine, or None when it cannot answer and
        ClickHouse has to."""
        placeholder_context = HogQLContext(team_id=self.team.pk)
        s3_table_func = build_function_call(
            url=self.url_pattern,
            queryable_folder=self.queryable_folder,
            format=read_format,
            **self._s3_credentials(),
            context=placeholder_context,
            table_size_mib=0,
            compression=compression,
        )
        try:
            quoted_placeholders = {k: escape_param_clickhouse(v) for k, v in placeholder_context.values.items()}
            # chdb doesn't support parameterized queries
            chdb_query = f"{chdb_set_statements(describe_settings)}DESCRIBE TABLE {s3_table_func}" % quoted_placeholders
            chdb_result = run_chdb_query(chdb_query)
        except Exception as chdb_error:
            self._capture_unexpected_chdb_error(chdb_error)
            return None

        reader = csv.reader(StringIO(chdb_result))
        return [tuple(row) for row in reader]

    def get_columns(
        self,
        safe_expose_ch_error: bool = True,
    ) -> DataWarehouseTableIntrospectedColumns:
        result: list[tuple[str, ...]] | None = None
        describe_settings = self._describe_settings()
        placeholder_context = HogQLContext(team_id=self.team.pk)
        # Use deltaLake() to get table schema for evolved tables
        describe_format = DataWarehouseTableFormat.Delta if self.format == "DeltaS3Wrapper" else self.format
        s3_table_func = build_function_call(
            url=self.url_pattern,
            queryable_folder=self.queryable_folder,
            format=describe_format,
            **self._s3_credentials(),
            context=placeholder_context,
            table_size_mib=0,  # Use the non-cluster s3 table function for chdb
        )
        chdb_compression = self._chdb_compression(describe_format)
        # chdb hangs in CI during tests
        if not TEST and chdb_compression is not None and self._chdb_may_read(describe_format):
            result = self._describe_with_chdb(describe_format, chdb_compression, describe_settings)

        if result is None:
            tag_queries(
                team_id=self.team.pk,
                table_id=self.id,
                warehouse_query=True,
                name="get_columns",
                product=Product.WAREHOUSE,
                feature=Feature.QUERY,
            )

            # The cluster is a little broken right now, and so this can intermittently fail.
            # See https://posthog.slack.com/archives/C076R4753Q8/p1756901693184169 for context
            attempts = 5
            for i in range(attempts):
                try:
                    result = sync_execute(
                        f"""DESCRIBE TABLE {s3_table_func}""",
                        args=placeholder_context.values,
                        settings=describe_settings,
                    )
                    break
                except Exception as err:
                    # A query-performance-limit error (timeout, memory, size) is a property of this
                    # query against this file, not a cluster blip - it fails the same way on every
                    # retry, so retrying only ties the request up for `attempts` rounds of the same
                    # multi-minute query instead of surfacing the failure.
                    is_terminal = classify_query_error(err) == QueryErrorCategory.QUERY_PERFORMANCE_ERROR
                    if is_terminal or i >= attempts - 1:
                        if not is_expected_warehouse_read_error(err):
                            capture_exception(err)
                        if safe_expose_ch_error:
                            self._safe_expose_ch_error(err)
                        else:
                            raise

                    # Pause execution slightly to not overload clickhouse
                    time.sleep(2**i)

        if result is None:
            raise Exception("No columns types provided by clickhouse in get_columns")

        columns: DataWarehouseTableIntrospectedColumns = {}
        for item in result:
            column_name = str(item[0])
            if REJECTED_COLUMN_NAME_CHARACTERS.intersection(column_name):
                raise Exception(
                    f"PostHog can't use the column name {column_name!r}. Column names can't contain "
                    "backticks, backslashes, line breaks, or null bytes. Rename the column, then try again."
                )
            clickhouse_type = self._nested_object_column_type(str(item[1]))
            columns[column_name] = DataWarehouseTableIntrospectedColumn(
                hogql=CLICKHOUSE_HOGQL_MAPPING[clean_type(clickhouse_type)].__name__,
                clickhouse=clickhouse_type,
                valid=True,
            )

        return columns

    def get_max_value_for_column(self, column: str) -> Any | None:
        try:
            placeholder_context = HogQLContext(team_id=self.team.pk)
            s3_table_func = build_function_call(
                url=self.url_pattern,
                queryable_folder=self.queryable_folder,
                format=self.format,
                **self._s3_credentials(),
                context=placeholder_context,
                table_size_mib=self.size_in_s3_mib,
            )

            tag_queries(
                team_id=self.team.pk,
                table_id=self.id,
                warehouse_query=True,
                name="get_max_value_for_column",
                product=Product.WAREHOUSE,
                feature=Feature.QUERY,
            )
            result = sync_execute(
                f"SELECT max({escape_clickhouse_identifier(column)}) FROM {s3_table_func}",
                args=placeholder_context.values,
                settings=DISABLE_HIVE_PARTITIONING_SETTINGS,
            )

            return result[0][0]
        except ClickHouseServerException as err:
            # CANNOT_EXTRACT_TABLE_STRUCTURE (636) is expected when the provided S3 path
            # has no non-empty/readable files for the configured format (e.g. before the
            # first successful sync). The caller handles a None return by resetting and
            # triggering a refresh.
            if err.code != 636 and not is_expected_warehouse_read_error(err):
                capture_exception(err)
            return None
        except Exception as err:
            if not is_expected_warehouse_read_error(err):
                capture_exception(err)
            return None

    def _count_fits_the_chdb_budget(self) -> bool:
        """Whether counting this table is worth one attempt inside run_chdb_query's budget.

        A count reads the whole dataset, and a table at or above the s3Cluster threshold cannot be
        read that way by one embedded process inside a fixed budget. Trying anyway spends the whole
        budget on every count of a large table before the cluster does the work regardless, so a
        table whose recorded size is already over the threshold goes straight to ClickHouse.
        A table with no recorded size counts as small, because that is what a table holds before
        its first size calculation.
        """
        return self.size_in_s3_mib is None or self.size_in_s3_mib < S3_CLUSTER_TABLE_SIZE_MIB

    def _count_with_chdb(self, compression: str) -> int | None:
        """The row count read by the embedded engine, or None when it cannot answer and ClickHouse
        has to."""
        placeholder_context = HogQLContext(team_id=self.team.pk)
        s3_table_func = build_function_call(
            url=self.url_pattern,
            queryable_folder=self.queryable_folder,
            format=self.format,
            **self._s3_credentials(),
            context=placeholder_context,
            table_size_mib=0,  # Use the non-cluster s3 table function for chdb
            compression=compression,
        )
        try:
            quoted_placeholders = {k: escape_param_clickhouse(v) for k, v in placeholder_context.values.items()}
            # chdb doesn't support parameterized queries
            chdb_query = f"SET use_hive_partitioning = 0; SELECT count() FROM {s3_table_func}" % quoted_placeholders

            chdb_result = run_chdb_query(chdb_query)
            reader = csv.reader(StringIO(chdb_result))
            rows = [tuple(row) for row in reader]
        except Exception as chdb_error:
            self._capture_unexpected_chdb_error(chdb_error)
            return None

        # An empty read carries no count, so ClickHouse answers instead of an IndexError on the
        # row that is not there.
        return int(rows[0][0]) if rows else None

    def get_count(self, safe_expose_ch_error=True) -> int:
        chdb_compression = self._chdb_compression(self.format)
        # chdb hangs in CI during tests
        if (
            not TEST
            and chdb_compression is not None
            and self._count_fits_the_chdb_budget()
            and self._chdb_may_read(self.format)
        ):
            chdb_count = self._count_with_chdb(chdb_compression)
            if chdb_count is not None:
                return chdb_count

        placeholder_context = HogQLContext(team_id=self.team.pk)
        s3_table_func = build_function_call(
            url=self.url_pattern,
            queryable_folder=self.queryable_folder,
            format=self.format,
            **self._s3_credentials(),
            context=placeholder_context,
            # The real size, so a table too large for one node is counted across the cluster
            # instead of on the node chdb already could not finish on.
            table_size_mib=self.size_in_s3_mib,
        )
        tag_queries(
            team_id=self.team.pk,
            table_id=self.id,
            warehouse_query=True,
            name="get_count",
            product=Product.WAREHOUSE,
            feature=Feature.QUERY,
        )

        # The cluster is a little broken right now, and so this can intermittently fail.
        # See https://posthog.slack.com/archives/C076R4753Q8/p1756901693184169 for context
        attempts = 5
        result = None
        for i in range(attempts):
            try:
                result = sync_execute(
                    f"SELECT count() FROM {s3_table_func}",
                    args=placeholder_context.values,
                    settings=DISABLE_HIVE_PARTITIONING_SETTINGS,
                )
                break
            except Exception as err:
                # A query-performance-limit error (timeout, memory, size) is a property of this
                # query against this file, not a cluster blip - it fails the same way on every
                # retry, so retrying only ties the request up for `attempts` rounds of the same
                # multi-minute query instead of surfacing the failure.
                is_terminal = classify_query_error(err) == QueryErrorCategory.QUERY_PERFORMANCE_ERROR
                if is_terminal or i >= attempts - 1:
                    if not is_expected_warehouse_read_error(err):
                        capture_exception(err)
                    if safe_expose_ch_error:
                        self._safe_expose_ch_error(err)
                    else:
                        raise

                # Pause execution slightly to not overload clickhouse
                time.sleep(2**i)

        if result is None:
            raise Exception("No count returned by clickhouse in get_count")

        return int(result[0][0])

    def get_function_call(self) -> tuple[str, HogQLContext]:
        try:
            placeholder_context = HogQLContext(team_id=self.team.pk)
            s3_table_func = build_function_call(
                url=self.url_pattern,
                queryable_folder=self.queryable_folder,
                format=self.format,
                **self._s3_credentials(),
                context=placeholder_context,
                table_size_mib=self.size_in_s3_mib,
            )

        except Exception as err:
            capture_exception(err)
            raise
        return s3_table_func, placeholder_context

    @classmethod
    def owning_schemas_by_history_table_id(
        cls, history_tables: Iterable["DataWarehouseTable"]
    ) -> dict[UUID, list[ExternalDataSchema]]:
        """Map standalone CDC history/companion tables (with no direct schema.table FK) to their owning schemas."""
        from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
            HISTORY_NAMING,
            LEGACY_HISTORY_NAMING,
            companion_resource_name,
        )
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name

        candidates = [t for t in history_tables if t.is_history_table and t.external_data_source_id is not None]
        if not candidates:
            return {}
        source_ids = {t.external_data_source_id for t in candidates if t.external_data_source_id is not None}
        sources_by_id = {
            t.external_data_source_id: t.external_data_source
            for t in candidates
            if t.external_data_source_id is not None and t.external_data_source is not None
        }
        pending_by_history_table_id: dict[UUID, list[ExternalDataSchema]] = {}
        active_by_history_table_id: dict[UUID, list[ExternalDataSchema]] = {}
        deleted_by_history_table_id: dict[UUID, list[ExternalDataSchema]] = {}
        active_by_source_and_name: dict[tuple[UUID, str], list[ExternalDataSchema]] = {}
        deleted_selection_by_source_and_name: dict[tuple[UUID, str], list[ExternalDataSchema]] = {}
        for schema in (
            ExternalDataSchema.objects.filter(source_id__in=source_ids)
            .filter(
                Q(deleted=False)
                | Q(deleted__isnull=True)
                | Q(enabled_columns__isnull=False)
                | Q(sync_type_config__has_key="history_pending_masks_by_table_id")
            )
            .select_related("source")
            .order_by("-updated_at")
        ):
            config = schema.sync_type_config if isinstance(schema.sync_type_config, dict) else {}
            raw_by_table = config.get("history_pending_masks_by_table_id")
            if isinstance(raw_by_table, dict):
                for raw_id, cols in raw_by_table.items():
                    if not isinstance(raw_id, str) or not (isinstance(cols, list) and cols):
                        continue
                    try:
                        parsed_id = UUID(raw_id)
                    except ValueError:
                        continue
                    pending_by_history_table_id.setdefault(parsed_id, []).append(schema)
            raw_history_id = config.get("history_table_id")
            if isinstance(raw_history_id, str):
                try:
                    parsed_history_id = UUID(raw_history_id)
                except ValueError:
                    parsed_history_id = None
                if parsed_history_id is not None:
                    if not schema.deleted:
                        active_by_history_table_id.setdefault(parsed_history_id, []).append(schema)
                    elif schema.enabled_columns is not None:
                        deleted_by_history_table_id.setdefault(parsed_history_id, []).append(schema)
            source = sources_by_id.get(schema.source_id) or schema.source
            if not schema.deleted:
                for naming in (HISTORY_NAMING, LEGACY_HISTORY_NAMING):
                    companion_name = build_table_name(source, companion_resource_name(schema.name, naming))
                    active_by_source_and_name.setdefault((schema.source_id, companion_name), []).append(schema)
            elif schema.enabled_columns is not None:
                for naming in (HISTORY_NAMING, LEGACY_HISTORY_NAMING):
                    companion_name = build_table_name(source, companion_resource_name(schema.name, naming))
                    deleted_selection_by_source_and_name.setdefault((schema.source_id, companion_name), []).append(
                        schema
                    )

        matched: dict[UUID, list[ExternalDataSchema]] = {}
        for table in candidates:
            if table.external_data_source_id is None:
                continue
            owners_by_id: dict[UUID, ExternalDataSchema] = {}
            for owner in pending_by_history_table_id.get(table.id, ()):
                owners_by_id[owner.id] = owner
            id_owners = active_by_history_table_id.get(table.id)
            if id_owners:
                for owner in id_owners:
                    owners_by_id.setdefault(owner.id, owner)
            else:
                name_key = (table.external_data_source_id, table.name)
                active_owners = active_by_source_and_name.get(name_key, ())
                for owner in active_owners:
                    owners_by_id.setdefault(owner.id, owner)
                if not active_owners:
                    deleted_owners = (
                        deleted_by_history_table_id.get(table.id)
                        or deleted_selection_by_source_and_name.get(name_key)
                        or []
                    )
                    for deleted_owner in deleted_owners:
                        owners_by_id.setdefault(deleted_owner.id, deleted_owner)
            if owners_by_id:
                matched[table.id] = list(owners_by_id.values())
        return matched

    @classmethod
    def owning_schemas_by_retained_table_id(
        cls, tables: Iterable["DataWarehouseTable"]
    ) -> dict[UUID, list[ExternalDataSchema]]:
        """Map unlinked non-history sourced tables (e.g. a former consolidated table left behind in `cdc_only`) to owning schemas."""
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import (
            build_table_name,
            resolve_table_and_folder_names,
        )

        candidates = [t for t in tables if not t.is_history_table and t.external_data_source_id is not None]
        if not candidates:
            return {}
        source_ids = {t.external_data_source_id for t in candidates if t.external_data_source_id is not None}
        sources_by_id = {
            t.external_data_source_id: t.external_data_source
            for t in candidates
            if t.external_data_source_id is not None and t.external_data_source is not None
        }
        pending_by_table_id: dict[UUID, list[ExternalDataSchema]] = {}
        active_by_retained_id: dict[UUID, list[ExternalDataSchema]] = {}
        deleted_by_retained_id: dict[UUID, list[ExternalDataSchema]] = {}
        cdc_only_by_source_and_name: dict[tuple[UUID, str], list[ExternalDataSchema]] = {}
        for schema in (
            ExternalDataSchema.objects.filter(source_id__in=source_ids)
            .filter(
                Q(deleted=False)
                | Q(deleted__isnull=True)
                | Q(enabled_columns__isnull=False)
                | Q(sync_type_config__has_key="history_pending_masks_by_table_id")
            )
            .select_related("source")
            .order_by("-updated_at")
        ):
            config = schema.sync_type_config if isinstance(schema.sync_type_config, dict) else {}
            raw_by_table = config.get("history_pending_masks_by_table_id")
            if isinstance(raw_by_table, dict):
                for raw_id, cols in raw_by_table.items():
                    if not isinstance(raw_id, str) or not (isinstance(cols, list) and cols):
                        continue
                    try:
                        parsed_id = UUID(raw_id)
                    except ValueError:
                        continue
                    pending_by_table_id.setdefault(parsed_id, []).append(schema)
            raw_retained = config.get("retained_table_ids")
            if isinstance(raw_retained, list):
                for raw_id in raw_retained:
                    if not isinstance(raw_id, str):
                        continue
                    try:
                        parsed_retained = UUID(raw_id)
                    except ValueError:
                        continue
                    if not schema.deleted:
                        active_by_retained_id.setdefault(parsed_retained, []).append(schema)
                    elif schema.enabled_columns is not None:
                        deleted_by_retained_id.setdefault(parsed_retained, []).append(schema)
            if (
                not schema.deleted
                and schema.sync_type == ExternalDataSchema.SyncType.CDC
                and schema.cdc_table_mode == "cdc_only"
            ):
                source = sources_by_id.get(schema.source_id) or schema.source
                names = resolve_table_and_folder_names(schema.name, schema.resolved_s3_folder_name)
                consolidated_name = build_table_name(source, names.table_storage_name)
                cdc_only_by_source_and_name.setdefault((schema.source_id, consolidated_name), []).append(schema)

        matched: dict[UUID, list[ExternalDataSchema]] = {}
        for table in candidates:
            if table.external_data_source_id is None:
                continue
            owners_by_id: dict[UUID, ExternalDataSchema] = {}
            for owner in pending_by_table_id.get(table.id, ()):
                owners_by_id[owner.id] = owner
            id_owners = active_by_retained_id.get(table.id)
            if id_owners:
                for owner in id_owners:
                    owners_by_id.setdefault(owner.id, owner)
            else:
                name_owners = cdc_only_by_source_and_name.get((table.external_data_source_id, table.name), ())
                for owner in name_owners:
                    owners_by_id.setdefault(owner.id, owner)
                if not name_owners:
                    for deleted_owner in deleted_by_retained_id.get(table.id, ()):
                        owners_by_id.setdefault(deleted_owner.id, deleted_owner)
            if owners_by_id:
                matched[table.id] = list(owners_by_id.values())
        return matched

    @classmethod
    def retained_unlinked_tables_for_schema(cls, schema: ExternalDataSchema) -> list["DataWarehouseTable"]:
        """Live non-history tables formerly linked to this schema (e.g. a consolidated table left behind in `cdc_only`)."""
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import (
            build_table_name,
            resolve_table_and_folder_names,
        )

        config = schema.sync_type_config if isinstance(schema.sync_type_config, dict) else {}
        raw_ids = config.get("retained_table_ids")
        retained_ids: list[UUID] = []
        if isinstance(raw_ids, list):
            for raw_id in raw_ids:
                if not isinstance(raw_id, str):
                    continue
                try:
                    parsed = UUID(raw_id)
                except ValueError:
                    continue
                if parsed != schema.table_id:
                    retained_ids.append(parsed)

        found_by_id: dict[UUID, DataWarehouseTable] = {}
        if retained_ids:
            for table in cls.objects.filter(
                team_id=schema.team_id, id__in=retained_ids, external_data_source_id=schema.source_id
            ).exclude(deleted=True):
                found_by_id[table.id] = table

        # Pre-existing `cdc_only` schemas may have unlinked their consolidated table before `retained_table_ids` existed.
        if schema.sync_type == ExternalDataSchema.SyncType.CDC and schema.cdc_table_mode == "cdc_only":
            names = resolve_table_and_folder_names(schema.name, schema.resolved_s3_folder_name)
            consolidated_name = build_table_name(schema.source, names.table_storage_name)
            for table in cls.objects.filter(
                team_id=schema.team_id,
                external_data_source_id=schema.source_id,
                name=consolidated_name,
            ).exclude(deleted=True):
                if table.id != schema.table_id and not table.is_history_table:
                    found_by_id.setdefault(table.id, table)

        return list(found_by_id.values())

    def _owning_schema_projection_rows(self) -> list[_OwningSchemaProjectionRow]:
        """Return projection/masking fields from owning schemas (active or soft-deleted with pending history masks)."""
        schema_rows = self.__dict__.get("_active_external_data_schemas")
        if schema_rows is None:
            if self.external_data_source_id is None:
                return []
            rows: list[_OwningSchemaProjectionRow] = [
                _OwningSchemaProjectionRow(
                    enabled_columns=enabled_columns if isinstance(enabled_columns, list) else None,
                    masked_columns=masked_columns if isinstance(masked_columns, list) else None,
                    sync_type_config=sync_type_config if isinstance(sync_type_config, dict) else {},
                    is_deleted=bool(deleted),
                )
                for enabled_columns, masked_columns, sync_type_config, deleted in (
                    ExternalDataSchema.objects.filter(team_id=self.team_id, table_id=self.id)
                    .exclude(deleted=True)
                    .values_list("enabled_columns", "masked_columns", "sync_type_config", "deleted")
                )
            ]
        else:
            rows = [
                _OwningSchemaProjectionRow(
                    enabled_columns=row.enabled_columns if isinstance(row.enabled_columns, list) else None,
                    masked_columns=row.masked_columns if isinstance(row.masked_columns, list) else None,
                    sync_type_config=row.sync_type_config if isinstance(row.sync_type_config, dict) else {},
                    is_deleted=bool(row.deleted),
                )
                for row in schema_rows
            ]
        if not rows and self.external_data_source_id is not None:
            owners = (
                self.owning_schemas_by_history_table_id([self]).get(self.id, [])
                if self.is_history_table
                else self.owning_schemas_by_retained_table_id([self]).get(self.id, [])
            )
            rows = [
                _OwningSchemaProjectionRow(
                    enabled_columns=owner.enabled_columns if isinstance(owner.enabled_columns, list) else None,
                    masked_columns=owner.masked_columns if isinstance(owner.masked_columns, list) else None,
                    sync_type_config=owner.sync_type_config if isinstance(owner.sync_type_config, dict) else {},
                    is_deleted=bool(owner.deleted),
                )
                for owner in owners
            ]
        return rows

    def _effective_column_source_names(self, row: _OwningSchemaProjectionRow) -> dict[str, str] | None:
        table_key = str(self.id)
        if self.queryable_folder:
            raw_by_folder = row.sync_type_config.get("snapshot_column_mappings_by_folder")
            folder_entry = (
                raw_by_folder.get(f"{table_key}:{self.queryable_folder}") if isinstance(raw_by_folder, dict) else None
            )
            if isinstance(folder_entry, dict) and isinstance(folder_entry.get("mapping"), dict):
                return {k: v for k, v in folder_entry["mapping"].items() if isinstance(k, str) and isinstance(v, str)}
        raw_folders = row.sync_type_config.get("column_source_names_folder_by_table_id")
        recorded_folder = raw_folders.get(table_key) if isinstance(raw_folders, dict) else None
        if isinstance(recorded_folder, str) and recorded_folder and self.queryable_folder != recorded_folder:
            # The schema's mapping belongs to a newer snapshot than this table pointer; fail closed.
            return None
        raw_by_table = row.sync_type_config.get("column_source_names_by_table_id")
        raw_table_map = raw_by_table.get(table_key) if isinstance(raw_by_table, dict) else None
        raw_source_map = (
            raw_table_map if isinstance(raw_table_map, dict) else row.sync_type_config.get("column_source_names")
        )
        return (
            {k: v for k, v in raw_source_map.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(raw_source_map, dict)
            else None
        )

    def _effective_ambiguous_storage_columns(self, row: _OwningSchemaProjectionRow) -> list[str] | None:
        table_key = str(self.id)
        if self.queryable_folder:
            raw_by_folder = row.sync_type_config.get("snapshot_column_mappings_by_folder")
            folder_entry = (
                raw_by_folder.get(f"{table_key}:{self.queryable_folder}") if isinstance(raw_by_folder, dict) else None
            )
            if isinstance(folder_entry, dict):
                raw_folder_ambig = folder_entry.get("ambiguous")
                return (
                    [col for col in raw_folder_ambig if isinstance(col, str)]
                    if isinstance(raw_folder_ambig, list) and raw_folder_ambig
                    else None
                )
        raw_by_table = row.sync_type_config.get("column_source_names_by_table_id")
        has_table_map = isinstance(raw_by_table, dict) and isinstance(raw_by_table.get(table_key), dict)
        raw_ambig_by_table = row.sync_type_config.get("ambiguous_storage_columns_by_table_id")
        if isinstance(raw_ambig_by_table, dict) and table_key in raw_ambig_by_table:
            raw_ambiguous = raw_ambig_by_table.get(table_key)
        elif has_table_map:
            raw_ambiguous = None
        else:
            raw_ambiguous = row.sync_type_config.get("ambiguous_storage_columns")
        return [col for col in raw_ambiguous if isinstance(col, str)] if isinstance(raw_ambiguous, list) else None

    def _filter_columns_for_active_selection(
        self,
        columns: dict[str, Any],
        rows: list[_OwningSchemaProjectionRow],
    ) -> dict[str, Any]:
        active_rows = [row for row in rows if not row.is_deleted]
        selection_rows = active_rows
        if not selection_rows and self.external_data_source_id is not None:
            selection_rows = [row for row in rows if row.enabled_columns is not None]
        if not selection_rows or not columns:
            return columns
        constrained_rows = [row for row in selection_rows if row.enabled_columns is not None]
        if not constrained_rows:
            return columns
        from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
            CAPTURE_COLUMNS,
            HISTORY_NAMING,
            LEGACY_HISTORY_NAMING,
        )
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import (
            filter_dwh_columns_by_enabled_columns,
        )
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
            canonical_source_column_names,
            metadata_uses_storage_aliases,
            resolve_column_selection_to_source_names,
        )

        # Intersect across constrained owners so an ambiguous legacy name match (e.g. `orders` vs `"Orders"`)
        # fails closed instead of letting an unrelated sibling with `enabled_columns=None` widen the projection.
        allowed_names: set[str] | None = None
        for row in constrained_rows:
            assert row.enabled_columns is not None
            raw_pks = row.sync_type_config.get("primary_key_columns")
            primary_keys = [pk for pk in raw_pks if isinstance(pk, str)] if isinstance(raw_pks, list) else None
            raw_inc = row.sync_type_config.get("incremental_field")
            incremental_field = raw_inc if isinstance(raw_inc, str) else None
            raw_metadata = row.sync_type_config.get("schema_metadata")
            metadata = raw_metadata if isinstance(raw_metadata, dict) else None
            column_source_names = self._effective_column_source_names(row)
            ambiguous_storage_columns = self._effective_ambiguous_storage_columns(row)
            known_source_columns = (
                canonical_source_column_names(metadata, column_source_names, ambiguous_storage_columns) or None
            )
            is_source_space = row.sync_type_config.get("enabled_columns_are_source_names") is True
            raw_legacy_map = row.sync_type_config.get("legacy_enabled_columns_mapping")
            raw_legacy_ambig = row.sync_type_config.get("legacy_enabled_columns_ambiguous")
            if not is_source_space and isinstance(raw_legacy_map, dict):
                selection_mapping: dict[str, str] | None = {
                    k: v for k, v in raw_legacy_map.items() if isinstance(k, str) and isinstance(v, str)
                }
                selection_ambiguous: list[str] | None = (
                    [c for c in raw_legacy_ambig if isinstance(c, str)] if isinstance(raw_legacy_ambig, list) else None
                )
                uses_aliases = True
            else:
                selection_mapping = column_source_names
                selection_ambiguous = ambiguous_storage_columns
                uses_aliases = (not is_source_space) and metadata_uses_storage_aliases(metadata, column_source_names)
            resolved_selection = resolve_column_selection_to_source_names(
                [col for col in row.enabled_columns if isinstance(col, str)],
                column_source_names=selection_mapping,
                known_source_columns=known_source_columns,
                ambiguous_storage_columns=selection_ambiguous,
                selection_uses_storage_aliases=uses_aliases,
            )
            filtered = filter_dwh_columns_by_enabled_columns(
                columns,
                resolved_selection.columns,
                primary_keys,
                incremental_field,
                fall_back_to_all_columns=False,
                known_source_columns=known_source_columns,
                column_source_names=column_source_names,
                ambiguous_storage_columns=ambiguous_storage_columns,
            )
            row_allowed = set(filtered.keys())
            allowed_names = row_allowed if allowed_names is None else (allowed_names & row_allowed)
        assert allowed_names is not None
        if self.is_history_table:
            naming = HISTORY_NAMING if self.has_ph_history_naming else LEGACY_HISTORY_NAMING
            allowed_names.update(naming.stamped_columns | CAPTURE_COLUMNS)
        return {name: definition for name, definition in columns.items() if name in allowed_names}

    def _table_mask_state(self, rows: list[_OwningSchemaProjectionRow] | None = None) -> _TableMaskState:
        """Resolved storage names masked (and newly masked while a rebuild is pending) on active schema(s)."""
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
            expand_masked_storage_names,
        )

        if rows is None:
            rows = self._owning_schema_projection_rows()

        masked_exact: set[str] = set()
        masked_unmapped: set[str] = set()
        pending_masked_exact: set[str] = set()
        pending_masked_unmapped: set[str] = set()
        table_id_str = str(self.id)
        for row in rows:
            column_source_names = self._effective_column_source_names(row)
            raw_metadata = row.sync_type_config.get("schema_metadata")
            raw_meta_cols = raw_metadata.get("columns") if isinstance(raw_metadata, dict) else None
            known_source_columns = (
                [col["name"] for col in raw_meta_cols if isinstance(col, dict) and isinstance(col.get("name"), str)]
                if isinstance(raw_meta_cols, list)
                else None
            )
            row_masked_raw = (
                [column for column in row.masked_columns if isinstance(column, str)]
                if not row.is_deleted and row.masked_columns is not None
                else []
            )
            row_masked = expand_masked_storage_names(row_masked_raw, column_source_names, known_source_columns)
            masked_exact.update(row_masked.mapped_exact)
            masked_unmapped.update(row_masked.unmapped_folded)
            if not row.is_deleted and row.sync_type_config.get("mask_rebuild_pending") is True:
                pending_list = row.sync_type_config.get("pending_masked_columns")
                if isinstance(pending_list, list):
                    pending_masked = expand_masked_storage_names(
                        [column for column in pending_list if isinstance(column, str)],
                        column_source_names,
                        known_source_columns,
                    )
                    pending_masked_exact.update(pending_masked.mapped_exact)
                    pending_masked_unmapped.update(pending_masked.unmapped_folded)
                else:
                    pending_masked_exact.update(row_masked.mapped_exact)
                    pending_masked_unmapped.update(row_masked.unmapped_folded)
            raw_by_table = row.sync_type_config.get("history_pending_masks_by_table_id")
            if isinstance(raw_by_table, dict):
                table_pending = raw_by_table.get(table_id_str)
                if isinstance(table_pending, list):
                    history_pending = expand_masked_storage_names(
                        [column for column in table_pending if isinstance(column, str)],
                        column_source_names,
                        known_source_columns,
                    )
                    pending_masked_exact.update(history_pending.mapped_exact)
                    pending_masked_unmapped.update(history_pending.unmapped_folded)
        return _TableMaskState(
            masked_exact=masked_exact,
            masked_unmapped=masked_unmapped,
            pending_masked_exact=pending_masked_exact,
            pending_masked_unmapped=pending_masked_unmapped,
        )

    def _masked_column_names(self) -> set[str]:
        """Folded raw column names masked on this table's active schema(s)."""
        return self._table_mask_state().masked

    def _direct_columns_are_complete(self) -> bool:
        """Whether this direct table's stored columns are the complete physical schema — i.e. no
        column-picker restriction (`ExternalDataSchema.enabled_columns`) is in effect. Only then may
        a direct `SELECT *` pass through literally; otherwise the fields are a subset and the star
        must expand from them. Reads the schema rows preloaded onto this instance by
        `_preload_active_external_data_schemas` (every direct-query DB build path calls it before
        `hogql_definition`); if they aren't preloaded, returns False (safe: expand) rather than issue
        a query on this hot table-build path."""
        schema_rows = self.__dict__.get("_active_external_data_schemas")
        if schema_rows is None:
            return False
        return len(schema_rows) > 0 and all(row.enabled_columns is None for row in schema_rows)

    def _direct_columns_are_restricted(self) -> bool:
        """Whether a column-picker restriction hides some of this direct table's columns. Reads the
        same preloaded schema rows as `_direct_columns_are_complete`; if they aren't preloaded,
        returns True (safe: the table prints as a projection of its own fields)."""
        schema_rows = self.__dict__.get("_active_external_data_schemas")
        if schema_rows is None:
            return True
        return any(row.enabled_columns is not None for row in schema_rows)

    def hogql_definition(
        self, modifiers: Optional["HogQLQueryModifiers"] = None
    ) -> (
        HogQLDataWarehouseTable
        | DirectPostgresTable
        | DirectMySQLTable
        | DirectSnowflakeTable
        | DirectRedshiftTable
        | DirectClickHouseTable
        | DirectMotherDuckTable
        | DirectTrinoTable
    ):
        # Deferred: importing data_warehouse's facade at module scope creates an import cycle
        # (data_warehouse models -> this model package -> data_warehouse.facade.sources -> ...).
        # These direct-query option keys are only needed here, at query-build time.
        from products.data_warehouse.backend.facade.sources import (  # noqa: PLC0415 — breaks an import cycle
            DIRECT_CLICKHOUSE_DATABASE_OPTION,
            DIRECT_CLICKHOUSE_TABLE_OPTION,
            DIRECT_MOTHERDUCK_CATALOG_OPTION,
            DIRECT_MOTHERDUCK_SCHEMA_OPTION,
            DIRECT_MOTHERDUCK_TABLE_OPTION,
            DIRECT_MYSQL_SCHEMA_OPTION,
            DIRECT_MYSQL_TABLE_OPTION,
            DIRECT_POSTGRES_CATALOG_OPTION,
            DIRECT_POSTGRES_SCHEMA_OPTION,
            DIRECT_POSTGRES_TABLE_OPTION,
            DIRECT_REDSHIFT_CATALOG_OPTION,
            DIRECT_REDSHIFT_SCHEMA_OPTION,
            DIRECT_REDSHIFT_TABLE_OPTION,
            DIRECT_SNOWFLAKE_CATALOG_OPTION,
            DIRECT_SNOWFLAKE_SCHEMA_OPTION,
            DIRECT_SNOWFLAKE_TABLE_OPTION,
            DIRECT_TRINO_CATALOG_OPTION,
            DIRECT_TRINO_SCHEMA_OPTION,
            DIRECT_TRINO_TABLE_OPTION,
        )
        from products.warehouse_sources.backend.logic.source_inputs import (  # noqa: PLC0415 - the store imports this model package
            SourceInputsStore,
        )

        is_direct = self.external_data_source is not None and self.external_data_source.is_direct_query
        columns = self.columns or {}
        if not is_direct:
            projection_rows = self._owning_schema_projection_rows()
            columns = self._filter_columns_for_active_selection(columns, projection_rows)
            mask_state = self._table_mask_state(projection_rows)
        else:
            mask_state = _TableMaskState(
                masked_exact=set(),
                masked_unmapped=set(),
                pending_masked_exact=set(),
                pending_masked_unmapped=set(),
            )
        if mask_state.pending_masked:
            columns = {
                name: definition for name, definition in columns.items() if not mask_state.is_pending_masked(name)
            }

        fields, structure = hogql_fields_and_structure_for_columns(
            columns,
            modifiers,
            column_order=self.column_order,
            keep_tuple_element_names=self.format in STRUCTURE_KEEPS_TUPLE_ELEMENT_NAMES,
        )

        is_managed_trino_table = (
            self.external_data_source is not None
            and self.external_data_source.is_managed_warehouse
            and self.url_pattern == "direct://trino"
        )
        if self.external_data_source and self.external_data_source.is_direct_postgres and not is_managed_trino_table:
            postgres_catalog = (
                self.options.get(DIRECT_POSTGRES_CATALOG_OPTION)
                if isinstance(self.options.get(DIRECT_POSTGRES_CATALOG_OPTION), str)
                else None
            )
            postgres_schema = (
                self.options.get(DIRECT_POSTGRES_SCHEMA_OPTION)
                if isinstance(self.options.get(DIRECT_POSTGRES_SCHEMA_OPTION), str)
                else SourceInputsStore.load_settings(self.external_data_source).get("schema", "public")
            )
            postgres_table_name = (
                self.options.get(DIRECT_POSTGRES_TABLE_OPTION)
                if isinstance(self.options.get(DIRECT_POSTGRES_TABLE_OPTION), str)
                else self.name
            )
            return DirectPostgresTable(
                name=self.name,
                fields=fields,
                postgres_catalog=postgres_catalog,
                postgres_schema=postgres_schema,
                postgres_table_name=postgres_table_name,
                external_data_source_id=str(self.external_data_source_id),
                column_restricted=self._direct_columns_are_restricted(),
                source_type=self.external_data_source.source_type,
                connection_metadata=self.external_data_source.connection_metadata,
            )

        if self.external_data_source and self.external_data_source.is_direct_mysql:
            job_inputs = SourceInputsStore.load(self.external_data_source)
            mysql_schema = (
                self.options.get(DIRECT_MYSQL_SCHEMA_OPTION)
                if isinstance(self.options.get(DIRECT_MYSQL_SCHEMA_OPTION), str)
                else job_inputs.get("schema") or job_inputs.get("database", "")
            )
            mysql_table_name = (
                self.options.get(DIRECT_MYSQL_TABLE_OPTION)
                if isinstance(self.options.get(DIRECT_MYSQL_TABLE_OPTION), str)
                else self.name
            )
            return DirectMySQLTable(
                name=self.name,
                fields=fields,
                mysql_schema=mysql_schema,
                mysql_table_name=mysql_table_name,
                external_data_source_id=str(self.external_data_source_id),
                column_restricted=self._direct_columns_are_restricted(),
                connection_metadata=self.external_data_source.connection_metadata,
            )

        if self.external_data_source and self.external_data_source.is_direct_snowflake:
            job_inputs = SourceInputsStore.load(self.external_data_source)
            snowflake_catalog = (
                self.options.get(DIRECT_SNOWFLAKE_CATALOG_OPTION)
                if isinstance(self.options.get(DIRECT_SNOWFLAKE_CATALOG_OPTION), str)
                else job_inputs.get("database")
            )
            snowflake_schema = (
                self.options.get(DIRECT_SNOWFLAKE_SCHEMA_OPTION)
                if isinstance(self.options.get(DIRECT_SNOWFLAKE_SCHEMA_OPTION), str)
                else job_inputs.get("schema", "")
            )
            snowflake_table_name = (
                self.options.get(DIRECT_SNOWFLAKE_TABLE_OPTION)
                if isinstance(self.options.get(DIRECT_SNOWFLAKE_TABLE_OPTION), str)
                else self.name
            )
            return DirectSnowflakeTable(
                name=self.name,
                fields=fields,
                snowflake_catalog=snowflake_catalog,
                snowflake_schema=snowflake_schema,
                snowflake_table_name=snowflake_table_name,
                external_data_source_id=str(self.external_data_source_id),
                column_restricted=self._direct_columns_are_restricted(),
                connection_metadata=self.external_data_source.connection_metadata,
            )

        if self.external_data_source and self.external_data_source.is_direct_redshift:
            # Redshift is a Postgres fork and reuses DirectPostgresTable's schema-qualified,
            # double-quoted table-reference rendering (see DirectRedshiftTable).
            job_inputs = SourceInputsStore.load(self.external_data_source)
            redshift_catalog = (
                self.options.get(DIRECT_REDSHIFT_CATALOG_OPTION)
                if isinstance(self.options.get(DIRECT_REDSHIFT_CATALOG_OPTION), str)
                else job_inputs.get("database")
            )
            redshift_schema = (
                self.options.get(DIRECT_REDSHIFT_SCHEMA_OPTION)
                if isinstance(self.options.get(DIRECT_REDSHIFT_SCHEMA_OPTION), str)
                else job_inputs.get("schema", "public")
            )
            redshift_table_name = (
                self.options.get(DIRECT_REDSHIFT_TABLE_OPTION)
                if isinstance(self.options.get(DIRECT_REDSHIFT_TABLE_OPTION), str)
                else self.name
            )
            return DirectRedshiftTable(
                name=self.name,
                fields=fields,
                postgres_catalog=redshift_catalog,
                postgres_schema=redshift_schema,
                postgres_table_name=redshift_table_name,
                external_data_source_id=str(self.external_data_source_id),
                column_restricted=self._direct_columns_are_restricted(),
                connection_metadata=self.external_data_source.connection_metadata,
            )

        # Engine-keyed like ClickHouse (no is_direct_motherduck) to satisfy the source-agnostic
        # guard; the is_direct_query check keeps synced sources' tables S3-backed.
        if (
            self.external_data_source
            and self.external_data_source.is_direct_query
            and self.external_data_source.direct_engine == "motherduck"
        ):
            job_inputs = SourceInputsStore.load(self.external_data_source)
            motherduck_database = (
                self.options.get(DIRECT_MOTHERDUCK_CATALOG_OPTION)
                if isinstance(self.options.get(DIRECT_MOTHERDUCK_CATALOG_OPTION), str)
                else job_inputs.get("database", "")
            )
            motherduck_schema = (
                self.options.get(DIRECT_MOTHERDUCK_SCHEMA_OPTION)
                if isinstance(self.options.get(DIRECT_MOTHERDUCK_SCHEMA_OPTION), str)
                else "main"
            )
            motherduck_table_name = (
                self.options.get(DIRECT_MOTHERDUCK_TABLE_OPTION)
                if isinstance(self.options.get(DIRECT_MOTHERDUCK_TABLE_OPTION), str)
                else self.name
            )
            return DirectMotherDuckTable(
                name=self.name,
                fields=fields,
                motherduck_database=motherduck_database,
                motherduck_schema=motherduck_schema,
                motherduck_table_name=motherduck_table_name,
                external_data_source_id=str(self.external_data_source_id),
                column_restricted=self._direct_columns_are_restricted(),
                connection_metadata=self.external_data_source.connection_metadata,
                has_complete_columns=self._direct_columns_are_complete(),
            )

        if (
            self.external_data_source
            and self.external_data_source.is_direct_query
            and (self.external_data_source.direct_engine == "trino" or is_managed_trino_table)
        ):
            job_inputs = SourceInputsStore.load(self.external_data_source)
            trino_catalog = (
                self.options.get(DIRECT_TRINO_CATALOG_OPTION)
                if isinstance(self.options.get(DIRECT_TRINO_CATALOG_OPTION), str)
                else job_inputs.get("catalog", "")
            )
            trino_schema = (
                self.options.get(DIRECT_TRINO_SCHEMA_OPTION)
                if isinstance(self.options.get(DIRECT_TRINO_SCHEMA_OPTION), str)
                else job_inputs.get("schema", "")
            )
            trino_table_name = (
                self.options.get(DIRECT_TRINO_TABLE_OPTION)
                if isinstance(self.options.get(DIRECT_TRINO_TABLE_OPTION), str)
                else self.name
            )
            return DirectTrinoTable(
                name=self.name,
                fields=fields,
                trino_catalog=trino_catalog,
                trino_schema=trino_schema,
                trino_table_name=trino_table_name,
                external_data_source_id=str(self.external_data_source_id),
                column_restricted=self._direct_columns_are_restricted(),
                connection_metadata=self.external_data_source.connection_metadata,
                has_complete_columns=self._direct_columns_are_complete(),
            )

        # Engine-keyed (no is_direct_clickhouse) to satisfy the source-agnostic guard. The
        # is_direct_query check is load-bearing: direct_engine ignores access_method, and a synced
        # source's tables must stay S3-backed — as a direct table, every ordinary query against
        # them fails (the printer's team_id guard doesn't skip DirectSQLTable).
        if (
            self.external_data_source
            and self.external_data_source.is_direct_query
            and self.external_data_source.direct_engine == "clickhouse"
        ):
            job_inputs = SourceInputsStore.load(self.external_data_source)
            # Every direct-ClickHouse table is discovered from the source's single configured
            # database, so the live source config is authoritative. Prefer it over the per-table
            # option, which can be stale — e.g. stored as "default" when the source was first synced
            # before a database was set — and would otherwise resolve to a database that doesn't
            # exist on the server. Fall back to the stored option only when no database is configured.
            configured_database = job_inputs.get("database")
            if isinstance(configured_database, str) and configured_database.strip():
                clickhouse_database = configured_database
            else:
                stored_database = self.options.get(DIRECT_CLICKHOUSE_DATABASE_OPTION)
                clickhouse_database = stored_database if isinstance(stored_database, str) else "default"
            clickhouse_table_name = (
                self.options.get(DIRECT_CLICKHOUSE_TABLE_OPTION)
                if isinstance(self.options.get(DIRECT_CLICKHOUSE_TABLE_OPTION), str)
                else self.name
            )
            return DirectClickHouseTable(
                name=self.name,
                fields=fields,
                clickhouse_database=clickhouse_database,
                clickhouse_table_name=clickhouse_table_name,
                external_data_source_id=str(self.external_data_source_id),
                column_restricted=self._direct_columns_are_restricted(),
                connection_metadata=self.external_data_source.connection_metadata,
                has_complete_columns=self._direct_columns_are_complete(),
            )

        # Replace fields with any redefined fields if they exist
        table_name_without_prefix = self.table_name_without_prefix()
        if table_name_without_prefix in external_tables:
            external_table_fields = resolve_external_table_fields(
                table_name_without_prefix,
                columns.keys(),
                masked_columns=mask_state.masked,
            )
        else:
            external_table_fields = None
        default_fields = external_tables.get("*", {})
        if external_table_fields is not None:
            fields = {**external_table_fields, **default_fields}
        else:
            # Hide the `_dlt` fields from tables
            if fields.get("_dlt_id") and fields.get("_dlt_load_id"):
                del fields["_dlt_id"]
                del fields["_dlt_load_id"]
                fields = {**fields, **default_fields}
            if fields.get("_ph_debug"):
                del fields["_ph_debug"]
                fields = {**fields, **default_fields}
            if fields.get(PARTITION_KEY):
                del fields[PARTITION_KEY]
                fields = {**fields, **default_fields}
            # Hidden rather than removed, so a saved query that names one of these still resolves.
            if self.is_history_table:
                for name in HISTORY_HIDDEN_COLUMNS:
                    if (field := fields.get(name)) is not None:
                        fields[name] = field.model_copy(update={"hidden": True})

        table_def = HogQLDataWarehouseTable(
            name=self.name,
            url=self.url_pattern,
            queryable_folder=self.queryable_folder,
            format=self.format,
            **self._s3_credentials(),
            fields=fields,
            structure=", ".join(structure),
            table_id=str(self.id),
            external_data_source_id=str(self.external_data_source_id) if self.external_data_source_id else None,
            source_type=self.external_data_source.source_type if self.external_data_source else None,
            is_history_table=self.is_history_table,
        )

        # Must resolve an unset option the same way _describe_settings does, by sending no setting.
        # Column detection reads the file through that method, so forcing a value here would query a
        # table under different quoting than the columns it was created from.
        if self._is_csv_format() and self.csv_allow_double_quotes is not None:
            table_def.top_level_settings = HogQLQuerySettings(
                format_csv_allow_double_quotes=self.csv_allow_double_quotes,
            )

        return table_def

    def get_clickhouse_column_type(self, column_name: str) -> Optional[str]:
        columns = self.columns or {}
        clickhouse_type = columns.get(column_name, None)

        if isinstance(clickhouse_type, dict) and columns[column_name].get("clickhouse"):
            clickhouse_type = columns[column_name].get("clickhouse")

            if clickhouse_type.startswith("Nullable("):
                clickhouse_type = clickhouse_type.replace("Nullable(", "")[:-1]

        return clickhouse_type

    def _is_csv_format(self) -> bool:
        return self.format in (
            DataWarehouseTable.TableFormat.CSV,
            DataWarehouseTable.TableFormat.CSVWithNames,
        )

    # ClickHouse error codes from CSV double-quote parse mismatches.
    # Wrong quoting causes ClickHouse to mis-split fields, producing
    # type errors on the mangled values.
    _CSV_PARSE_ERROR_CODES = frozenset(
        {
            27,  # CANNOT_PARSE_INPUT ("expected ',' at end of stream")
            117,  # INCORRECT_DATA ("Expected end of line")
            636,  # CANNOT_EXTRACT_TABLE_STRUCTURE (wraps inner parse errors like 117)
        }
    )

    # Code 636 also comes back when the path matches no file, or every file is empty, which no
    # quote setting can fix. `_safe_expose_ch_error` already carries the copy for both.
    _CSV_NO_DATA_ERRORS = ("there are no files with provided path", "file is empty")

    def _csv_parses_with_double_quotes(self, allow_double_quotes: bool) -> bool:
        """Read a few rows under one quote setting. False when the rows don't parse; any other
        failure (credentials, a missing file) is raised with a user-facing message."""
        ctx = HogQLContext(team_id=self.team.pk)
        func = build_function_call(
            url=self.url_pattern,
            queryable_folder=self.queryable_folder,
            format=self.format,
            **self._s3_credentials(),
            context=ctx,
            table_size_mib=0,
        )
        try:
            sync_execute(
                f"SELECT 1 FROM {func} LIMIT 100",
                args=ctx.values,
                settings={
                    **DISABLE_HIVE_PARTITIONING_SETTINGS,
                    "format_csv_allow_double_quotes": 1 if allow_double_quotes else 0,
                },
            )
        except ClickHouseServerException as e:
            if any(needle in e.message for needle in self._CSV_NO_DATA_ERRORS):
                self._safe_expose_ch_error(e)
            if e.code in self._CSV_PARSE_ERROR_CODES:
                return False
            if not is_expected_warehouse_read_error(e):
                capture_exception(e)
            self._safe_expose_ch_error(e)
        return True

    def detect_csv_double_quotes_setting(self) -> bool | None:
        """Return the csv_allow_double_quotes setting that parses this file, or None when neither does.

        RFC 4180 is tried first because almost every CSV export quotes fields that contain a comma.
        Each probe reads a sample rather than the whole file, so a file whose quoting only varies
        past the sample stays undisambiguated and takes the RFC 4180 answer. That is the same
        setting ClickHouse applies to an unset option, so the sample bounds how much this method
        can learn, not how correct its answer is. False comes back only when RFC 4180 fails.
        """
        tag_queries(
            team_id=self.team.pk,
            table_id=self.id,
            warehouse_query=True,
            name="detect_csv_double_quotes",
            product=Product.WAREHOUSE,
            feature=Feature.QUERY,
        )
        for allow_double_quotes in (True, False):
            if self._csv_parses_with_double_quotes(allow_double_quotes):
                return allow_double_quotes
        return None

    def _validate_csv_double_quotes_setting(self) -> None:
        """Validate the user-chosen csv_allow_double_quotes setting by trying to parse data rows.
        Raises Exception with a helpful message if parsing fails."""
        setting = bool(self.csv_allow_double_quotes)
        tag_queries(
            team_id=self.team.pk,
            table_id=self.id,
            warehouse_query=True,
            name="validate_csv_double_quotes",
            product=Product.WAREHOUSE,
            feature=Feature.QUERY,
        )
        if self._csv_parses_with_double_quotes(setting):
            return

        # Naming the other setting is only useful when it actually parses the file. When neither
        # does, the same advice sends the user toggling between two failing options.
        if self._csv_parses_with_double_quotes(not setting):
            other_label = "Literal quotes" if setting else "RFC 4180 double quotes"
            raise Exception(
                "Your CSV didn't parse with the quote setting you picked. "
                f"Set CSV quote handling to '{other_label}', then save again."
            )
        raise Exception(
            "Your CSV didn't parse with either quote setting. Check that the file is comma-separated "
            "and that every row has the same number of values."
        )

    def _safe_expose_ch_error(self, err):
        # Classify against the raw ClickHouse message: wrap_clickhouse_query_error may rewrite the
        # message for some codes (e.g. STD_EXCEPTION), which would hide the substrings we key on.
        raw_message = raw_error_message(err)
        user_facing_message = classify_warehouse_read_error(err)
        err = wrap_clickhouse_query_error(err)

        # Only ClickHouse ServerException-derived errors carry a `.message`. Everything else —
        # transient connection/read errors (e.g. an EOFError from a dropped ClickHouse socket) and
        # already-translated APIExceptions like ClickHouseAtCapacity — has no `.message`, so re-raise
        # it untouched. Masking these as a storage-bucket misconfiguration would hide a retryable
        # error (or an already user-safe one) behind a misleading user-facing message.
        if not hasattr(err, "message"):
            raise err

        # A cancelled query here means our own client timed out reading, not a bad file or bucket.
        if classify_query_error(err) == QueryErrorCategory.CANCELLED:
            raise Exception(
                "Reading the files from your storage bucket took too long and the query was cancelled. "
                "This is usually temporary - try again, or narrow the URL pattern if the dataset is very large."
            )

        # ClickHouse's own deltaLake() S3 table function hits the same transient object-store
        # blips as delta-rs (see TRANSIENT_OBJECT_STORE_ERRORS), just wrapped in a ClickHouse
        # exception instead of an OSError/DeltaError. Recognize it here too, before the generic
        # bucket-misconfiguration fallback below, so it's classified as retryable instead of
        # blamed on the customer's credentials or URL pattern.
        # Deferred: pipelines.core.delta.errors pulls in posthog.temporal.common.errors ->
        # temporalio, which must stay off django.setup(), where this model loads in every process.
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (  # noqa: PLC0415
            TRANSIENT_OBJECT_STORE_ERRORS,
            TransientObjectStoreError,
        )

        if any(needle in raw_message for needle in TRANSIENT_OBJECT_STORE_ERRORS):
            raise TransientObjectStoreError(raw_message)

        if user_facing_message is not None:
            raise Exception(user_facing_message)

        # NETWORK_ERROR, SOCKET_TIMEOUT and the other codes in INTERNAL_CH_ERROR_USER_MESSAGES are
        # ClickHouse-infrastructure conditions with nothing to do with the customer's bucket.
        # wrap_clickhouse_query_error already gave them their own safe, generic message; the bucket
        # fallback below would otherwise send the customer chasing credentials for a problem on our end.
        code_name = getattr(err, "code_name", None)
        if code_name and (infra_message := INTERNAL_CH_ERROR_USER_MESSAGES.get(code_name.upper())):
            raise Exception(infra_message)

        raise Exception(
            "Could not read the files from your storage bucket. Check that the files URL pattern, file format, "
            "and credentials are correct, then try again."
        )


@database_sync_to_async
def get_table_by_url_pattern_and_source(url_pattern: str, source_id: UUID, team_id: int) -> DataWarehouseTable:
    return DataWarehouseTable.objects.filter(Q(deleted=False) | Q(deleted__isnull=True)).get(
        team_id=team_id, external_data_source_id=source_id, url_pattern=url_pattern
    )


@database_sync_to_async
def get_table_by_schema_id(schema_id: str, team_id: int):
    return ExternalDataSchema.objects.get(id=schema_id, team_id=team_id).table


def create_datawarehousetable(**kwargs: Any) -> DataWarehouseTable:
    return DataWarehouseTable.objects.create(**kwargs)


@database_sync_to_async
def acreate_datawarehousetable(**kwargs: Any) -> DataWarehouseTable:
    return create_datawarehousetable(**kwargs)
