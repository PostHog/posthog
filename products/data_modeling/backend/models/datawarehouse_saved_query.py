import re
import uuid
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Optional, Union
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Expression
from django.db.models.fields.json import KeyTextTransform, KeyTransform

import structlog
from opentelemetry import trace

if TYPE_CHECKING:
    from posthog.schema import HogQLQueryModifiers

    from posthog.models.user import User

    from products.data_modeling.backend.logic.describe_columns import ZeroRowJevPlan

from posthog.hogql import ast
from posthog.hogql.database.database import (
    MODELS_NAMESPACE_QUERY_ERROR,
    MODELS_NAMESPACE_ROOT_ERROR,
    Database,
    is_reserved_models_name,
    is_reserved_system_name,
)
from posthog.hogql.database.direct_clickhouse_table import DirectClickHouseTable
from posthog.hogql.database.direct_motherduck_table import DirectMotherDuckTable
from posthog.hogql.database.direct_mysql_table import DirectMySQLTable
from posthog.hogql.database.direct_postgres_table import DirectPostgresTable
from posthog.hogql.database.direct_redshift_table import DirectRedshiftTable
from posthog.hogql.database.direct_snowflake_table import DirectSnowflakeTable
from posthog.hogql.database.direct_trino_table import DirectTrinoTable
from posthog.hogql.database.models import DecimalDatabaseField, FieldOrTable, SavedQuery, clickhouse_decimal_scale
from posthog.hogql.database.s3_table import (
    DataWarehouseTable as HogQLDataWarehouseTable,
    S3Table,
)
from posthog.hogql.parser import parse_select

from posthog.clickhouse.client.limit import app_org_concurrency_slot
from posthog.clickhouse.query_tagging import Feature, Product, tag_contains_user_hogql, tags_context
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models.utils import CreatedMetaFields, DeletedMetaFields, UpdatedMetaFields, UUIDTModel
from posthog.schema_enums import DataWarehouseSavedQueryOrigin
from posthog.sync import database_sync_to_async

from products.data_modeling.backend.facade.contracts import (
    VIEW_ENGINE_ANNOTATIONS,
    SchedulingUnavailableError,
    ViewEngine,
)
from products.data_modeling.backend.facade.enums import MaterializationRunTrigger
from products.data_modeling.backend.logic.incremental_filter import bind_window_start_sql
from products.warehouse_sources.backend.facade.hogql import (
    LEGACY_CLICKHOUSE_HOGQL_MAPPING,
    STR_TO_HOGQL_MAPPING,
    hogql_type_name_for_clickhouse_type,
    reconstruct_ordered_columns,
    remove_named_tuples,
)
from products.warehouse_sources.backend.facade.sources import NamingConvention

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)

TEST_VIEW_EXPIRY_INTERVAL = timedelta(days=7)


def validate_saved_query_name(value: str) -> None:
    if value == "models":
        raise ValidationError(MODELS_NAMESPACE_ROOT_ERROR, params={"value": value})
    if is_reserved_system_name(value):
        raise ValidationError(
            "The system namespace is reserved for built-in tables. Choose a different view name.",
            params={"value": value},
        )

    if not re.match(r"^[A-Za-z_$][A-Za-z0-9_.$]*$", value):
        raise ValidationError(
            f"{value} is not a valid view name. View names can only contain letters, numbers, '_', '.', or '$' ",
            params={"value": value},
        )

    # This doesnt protect us from naming a table the same as a warehouse table
    database = Database()
    all_keys = list(vars(database).keys())
    table_names = [key for key in all_keys if isinstance(getattr(database, key), ast.Table)]

    if value in table_names:
        raise ValidationError(
            f"{value} is not a valid view name. View names cannot overlap with PostHog table names.",
            params={"value": value},
        )


class NoSchedulableDagError(Exception):
    """Raised when no DAG can schedule a saved query: none is on v2, and there is no node to
    bootstrap one from."""


class DataWarehouseSavedQuery(CreatedMetaFields, UUIDTModel, UpdatedMetaFields, DeletedMetaFields):
    class Status(models.TextChoices):
        """Possible states of this SavedQuery."""

        CANCELLED = "Cancelled"
        MODIFIED = "Modified"  # if the model definition has changed and hasn't been materialized since
        COMPLETED = "Completed"
        FAILED = "Failed"
        RUNNING = "Running"
        SKIPPED = "Skipped"

    class Origin(models.TextChoices):
        """Possible origin of this SavedQuery"""

        DATA_WAREHOUSE = DataWarehouseSavedQueryOrigin.DATA_WAREHOUSE
        ENDPOINT = DataWarehouseSavedQueryOrigin.ENDPOINT
        MANAGED_VIEWSET = DataWarehouseSavedQueryOrigin.MANAGED_VIEWSET

    name = models.CharField(max_length=128, validators=[validate_saved_query_name])
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    latest_error = models.TextField(default=None, null=True, blank=True)
    columns = models.JSONField(
        default=dict,
        null=True,
        blank=True,
        help_text="Dict of all columns with ClickHouse type (including Nullable())",
    )
    # Postgres jsonb does not preserve `columns` key order, so this records the SELECT order
    # captured at write time. Null on rows saved before this field existed (they fall back to
    # jsonb key order). Internal only, not exposed through the API.
    column_order = models.JSONField(
        default=None,
        null=True,
        blank=True,
        help_text="Ordered column names capturing SELECT order (columns jsonb loses key order). Not user-facing.",
    )
    external_tables = models.JSONField(default=list, null=True, blank=True, help_text="List of all external tables")
    query = models.JSONField(default=dict, null=True, blank=True, help_text="HogQL query")
    # Null on rows that predate the column; the write path accepts any token for those until their first edit.
    query_revision = models.UUIDField(default=uuid.uuid4, null=True, blank=True)
    query_updated_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        null=True, choices=Status, max_length=64, help_text="The status of when this SavedQuery last ran."
    )
    last_run_at = models.DateTimeField(
        null=True,
        help_text="The timestamp of this SavedQuery's last run (if any).",
    )
    sync_frequency_interval = models.DurationField(default=None, null=True, blank=True)

    # In case the saved query is materialized to a table, this will be set
    table = models.ForeignKey(
        "warehouse_sources.DataWarehouseTable", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    is_materialized = models.BooleanField(default=False, blank=True, null=True)

    # The name of the view at the time of soft deletion
    deleted_name = models.CharField(max_length=128, default=None, null=True, blank=True)

    # If this view is managed by a DataWarehouseManagedViewSet, this will be set
    managed_viewset = models.ForeignKey(
        "data_modeling.DataWarehouseManagedViewSet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="saved_queries",
    )
    folder = models.ForeignKey(
        "data_tools.DataWarehouseSavedQueryFolder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Optional folder used to organize this saved query in the SQL editor sidebar.",
    )

    origin = models.CharField(
        choices=Origin, help_text="Where this SavedQuery is created.", default=None, null=True, blank=True
    )

    is_test = models.BooleanField(
        default=False, help_text="Whether this view is for testing only and will auto-expire."
    )
    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="When this test view should be automatically deleted."
    )

    semantic_enrichment_hash = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text="Fingerprint of the view definition and column set used to skip AI semantic-description "
        "regeneration when nothing relevant changed. Not user-facing.",
    )

    # Config and progress are split because the API writes the first and the materialization
    # activity writes the second, concurrently. Two fields let the worker save its progress with
    # update_fields without clobbering a config edit that landed mid-run.
    incremental_config = models.JSONField(
        default=None,
        null=True,
        blank=True,
        help_text="Incremental materialization settings: enabled, incremental_key, unique_key, "
        "lookback_seconds. Null means this view is always fully refreshed.",
    )
    incremental_state = models.JSONField(
        default=None,
        null=True,
        blank=True,
        help_text="Incremental materialization progress: watermark, definition_fingerprint, "
        "last_full_refresh_at, last_run_mode. System-written, not user-editable.",
    )

    def _validate_models_namespace(self) -> None:
        if self.name == "models":
            message = MODELS_NAMESPACE_ROOT_ERROR
        elif is_reserved_models_name(self.name) and self.origin in {self.Origin.ENDPOINT, self.Origin.MANAGED_VIEWSET}:
            message = MODELS_NAMESPACE_QUERY_ERROR
        else:
            return
        # A query saved with this name before the reservation existed must stay editable. Materialization
        # and other system writes call save() on it without changing the name.
        if (
            not self._state.adding
            and type(self).objects.filter(pk=self.pk, team_id=self.team_id, name=self.name).exists()
        ):
            return
        raise ValidationError({"name": message})

    def clean(self) -> None:
        super().clean()
        self._validate_models_namespace()

    def save(self, *args, **kwargs):
        self._validate_models_namespace()
        if self.is_test and not self.expires_at:
            from django.utils import timezone

            self.expires_at = timezone.now() + TEST_VIEW_EXPIRY_INTERVAL
        elif not self.is_test and self.expires_at:
            self.expires_at = None
        super().save(*args, **kwargs)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "name"],
                name="posthog_datawarehouse_saved_query_unique_name",
            )
        ]
        db_table = "posthog_datawarehousesavedquery"
        indexes = [
            # The HogQL database build reads a team's live saved queries ordered by name on
            # every query. ~Q(deleted=True) compiles to the same SQL as .exclude(deleted=True),
            # so the planner matches the partial predicate without proving implication.
            models.Index(
                fields=["team_id", "name"],
                name="dwsavedquery_team_live_name",
                condition=~models.Q(deleted=True),
            ),
            # The daily materialized view health check reads the live materialized views of a
            # batch of teams. Without `is_materialized` in the key it reads every live saved query
            # those teams own. The partial condition matches the index above, for the same reason.
            models.Index(
                fields=["team_id", "is_materialized"],
                name="dwsavedquery_team_live_matvw",
                condition=~models.Q(deleted=True),
            ),
            models.Index(
                fields=["team_id", "-created_at"],
                name="dwsavedquery_team_live_created",
                condition=~models.Q(deleted=True),
            ),
        ]

    @property
    def name_chain(self) -> list[str]:
        return self.name.split(".")

    @property
    def engine(self) -> ViewEngine:
        # The list defers `query` and annotates its engine keys, so reading `query` there would load it once per row.
        return ViewEngine.from_annotated(self) or ViewEngine.from_query(self.query)

    @tracer.start_as_current_span("saved_query.schedule_materialization")
    def schedule_materialization(
        self,
        *,
        frequency_target: timedelta | None = None,
        reconcile: bool = True,
        trigger_immediate_run: bool = False,
        triggered_by_id: int | None = None,
    ):
        """
        Put this saved query on the schedule that will materialize it.

        frequency_target is written to the query's DAG node(s), which are the only store of
        cadence. None carries no frequency opinion and leaves existing targets alone.

        trigger_immediate_run is for callers enabling materialization: it starts the first
        materialization right away instead of waiting for the node's cadence tier to fire.
        Callers merely updating frequency must leave it False. The start is best effort, so a
        failure to start never disables materialization, because the tier still covers the query.

        triggered_by_id is the person who enabled materialization, and is who hears about it if
        that first run fails.

        A rejected frequency propagates to the caller. A Temporal outage propagates as
        SchedulingUnavailableError and leaves is_materialized as it is: an outage says nothing
        about the query, and the schedules that already back it keep running. Any other failure
        disables materialization, because the alternative is a query that reports itself
        materialized while nothing is scheduled to materialize it.
        """
        from products.data_modeling.backend.facade.contracts import (
            MissingDagNodeError,
            UnsatisfiableFrequencyError,
            UnsupportedFrequencyTargetError,
        )
        from products.data_modeling.backend.logic.schedule_reconcile import (
            apply_saved_query_frequency_target,
            bootstrap_dag_to_tiers,
        )
        from products.data_modeling.backend.models.node import Node
        from products.data_modeling.backend.schedule import get_v2_saved_query_ids, is_transient_temporal_error

        node: Node | None = None
        try:
            # If this query's DAG runs on cadence tiers, those tiers materialize it.
            # This Temporal lookup stays inside the try so that, if it fails, we honor the failure
            # contract below rather than leaving is_materialized=True with no schedule backing it.
            # An unreachable Temporal is the exception: it goes to the caller, which knows whether
            # a schedule already backs the query.
            try:
                on_v2 = self.id in get_v2_saved_query_ids([self.id])
            except Exception as e:
                if is_transient_temporal_error(e):
                    raise SchedulingUnavailableError(
                        f"Temporal is unavailable to schedule saved query {self.id}"
                    ) from e
                raise
            node = (
                Node.objects.filter(team_id=self.team_id, saved_query_id=self.id)
                .select_related("dag", "dag__team")
                .order_by("created_at")
                .first()
            )
            dag_to_bootstrap = None
            if not on_v2:
                # Nothing creates a DAG's first tier outside the migration commands, so a
                # brand-new team has nothing to materialize it. Bootstrap it onto tiers instead.
                if node is not None and node.dag is not None:
                    dag_to_bootstrap = node.dag
                    on_v2 = True

            if on_v2:
                if node is None:
                    # v2 executes nodes, so scheduling without one would report success while
                    # nothing ever materializes the query. Fail into the contract below instead,
                    # which clears is_materialized and captures the error.
                    raise MissingDagNodeError(
                        f"Saved query {self.id} is on a v2 team but has no DAG node to schedule through"
                    )
                if frequency_target is not None:
                    # A bootstrap reconciles the whole DAG once below, once the target has landed,
                    # so asking for a second pass here would only repeat it.
                    apply_saved_query_frequency_target(
                        self, frequency_target, reconcile=reconcile and dag_to_bootstrap is None
                    )
                if dag_to_bootstrap is not None:
                    # Last, so a frequency the validation above rejects leaves no seeded targets and
                    # no schedules behind: on_commit fires immediately for the callers that are not
                    # inside an atomic block, and two of the three are not.
                    bootstrap_dag_to_tiers(dag_to_bootstrap, requested_by=self)
                if trigger_immediate_run:
                    # Deferred to commit so the run sees the enable's writes (endpoints enable
                    # runs inside an atomic block); immediate under autocommit.
                    transaction.on_commit(partial(self._start_immediate_materialization, triggered_by_id))
                return

            raise NoSchedulableDagError(f"Saved query {self.id} has no DAG that can schedule it")
        except (UnsatisfiableFrequencyError, UnsupportedFrequencyTargetError):
            # The query is fine — the requested frequency is not. Surface it to the caller
            # instead of silently disabling materialization.
            raise
        except SchedulingUnavailableError as e:
            capture_exception(e, {"saved_query_id": self.id, "team_id": self.team_id})
            logger.warning("schedule_materialization_temporal_unavailable", saved_query_id=str(self.id))
            raise
        except Exception as e:
            capture_exception(
                e,
                {
                    "saved_query_id": self.id,
                    "saved_query_name": self.name,
                    "team_id": self.team_id,
                    "dag_id": str(node.dag_id) if node is not None else None,
                },
            )
            logger.exception(
                "failed_to_schedule_saved_query",
                team_id=self.team_id,
                saved_query_id=str(self.id),
                error=str(e),
            )

            # Disable materialization for this view if we failed to schedule the workflow
            # We can re-enable schedules via the resume_schedule API endpoint
            self.is_materialized = False
            self.save(update_fields=["is_materialized"])

    def _start_immediate_materialization(self, triggered_by_id: int | None = None) -> None:
        from products.data_modeling.backend.logic.node_materialization import materialize_saved_query

        try:
            materialize_saved_query(self, trigger=MaterializationRunTrigger.MANUAL, triggered_by_id=triggered_by_id)
        except Exception as e:
            capture_exception(e, {"saved_query_id": self.id, "saved_query_name": self.name})
            logger.exception(
                "failed_to_start_initial_materialization",
                team_id=self.team_id,
                saved_query_id=str(self.id),
            )

    def revert_materialization(self, *, delete_joins: bool = True):
        from products.data_modeling.backend.logic.node_suspension import unsuspend_saved_query
        from products.data_modeling.backend.logic.schedule_reconcile import apply_saved_query_frequency_target

        self.sync_frequency_interval = None
        self.last_run_at = None
        self.latest_error = None
        self.status = None
        self.is_materialized = False

        with transaction.atomic():
            self.table_id = (
                DataWarehouseSavedQuery.objects.select_for_update()
                .filter(pk=self.pk)
                .values_list("table_id", flat=True)
                .first()
            )
            # delete the materialized table reference
            if self.table is not None:
                self.table.soft_delete(delete_joins=delete_joins)
                self.table_id = None

            self.save()

        # A reverted matview must also leave its cadence tier, or it would keep being
        # materialized on tiered v2. Best-effort — the revert itself already succeeded.
        try:
            apply_saved_query_frequency_target(self, None)
        except Exception as e:
            capture_exception(e, {"saved_query_id": self.id, "saved_query_name": self.name})
            logger.exception(
                "failed_to_clear_frequency_target_on_revert",
                team_id=self.team_id,
                saved_query_id=str(self.id),
            )

        # The circuit breaker suspended a materialization that no longer exists, so the marker
        # would outlive it and keep reporting a view its owner stopped themselves.
        try:
            unsuspend_saved_query(self, by="revert")
        except Exception as e:
            capture_exception(e, {"saved_query_id": self.id, "saved_query_name": self.name})
            logger.exception(
                "failed_to_clear_suspension_on_revert",
                team_id=self.team_id,
                saved_query_id=str(self.id),
            )

    def soft_delete(self) -> None:
        self.deleted = True
        self.deleted_at = datetime.now()
        self.deleted_name = self.name
        self.name = f"POSTHOG_DELETED_{uuid.uuid4()}"

        self.save()
        transaction.on_commit(self._delete_dag_nodes, robust=True)

    def _delete_dag_nodes(self) -> None:
        from products.data_modeling.backend.logic.saved_query_dag_sync import delete_nodes_and_reconcile
        from products.data_modeling.backend.models.node import Node

        delete_nodes_and_reconcile(self.team_id, Node.objects.filter(team_id=self.team_id, saved_query=self))

    def set_columns(self, columns: dict[str, Any]) -> None:
        """Assign ``columns`` and record its SELECT order together.

        The single chokepoint for persisting columns: the caller passes an ordered dict (SELECT /
        ClickHouse output order), and both the jsonb payload and the ordered names are set here so
        they can never drift. Never assign ``self.columns`` directly at a persist site.
        """
        self.columns = columns
        self.column_order = list(columns.keys())

    def stores_columns(self, columns: dict[str, Any]) -> bool:
        """Whether ``set_columns(columns)`` would leave this view's stored columns unchanged."""
        return columns == self.columns and list(columns.keys()) == self.column_order

    @property
    def sql(self) -> str:
        """The stored SQL as every reader outside a materialization run sees it: the incremental
        window start bound to NULL. A run binds the real window start on the parsed query instead."""
        return _bound_sql(self.query.get("query") if isinstance(self.query, dict) else None)

    @tracer.start_as_current_span("saved_query.infer_columns")
    def get_columns(
        self,
        user: Optional["User"] = None,
        *,
        bypass_warehouse_access_control: bool = False,
        database: Database | None = None,
        jev_plan: Optional["ZeroRowJevPlan"] = None,
    ) -> dict[str, dict[str, Any]]:
        from products.data_modeling.backend.logic.describe_columns import (  # noqa: PLC0415 — keeps the heavy dep off the import path
            describe_query_columns,
        )

        # Resolve as the acting user so warehouse access control is enforced against them - a userless
        # build fails closed and denies every warehouse table, breaking column inference for all users.
        with tags_context(product=Product.WAREHOUSE, feature=Feature.DATA_MODELING):
            tag_contains_user_hogql()
            # Printing the AST back to HogQL text would drop COLUMNS(...) and table column alias lists.
            with app_org_concurrency_slot(self.team):
                described_columns = describe_query_columns(
                    parse_select(self.sql),
                    team=self.team,
                    user=user,
                    bypass_warehouse_access_control=bypass_warehouse_access_control,
                    database=database,
                    jev_plan=jev_plan,
                )

        return {
            column.name: {
                "hogql": hogql_type_name_for_clickhouse_type(column.ch_type),
                "clickhouse": column.ch_type,
                "valid": True,
            }
            for column in described_columns
        }

    def get_clickhouse_column_type(self, column_name: str) -> Optional[str]:
        columns = self.columns or {}
        clickhouse_type = columns.get(column_name, None)

        if isinstance(clickhouse_type, dict) and columns[column_name].get("clickhouse"):
            clickhouse_type = columns[column_name].get("clickhouse")

            if clickhouse_type.startswith("Nullable("):
                clickhouse_type = clickhouse_type.replace("Nullable(", "")[:-1]

        return clickhouse_type

    @property
    def s3_tables(self):
        return self.get_s3_tables()

    @tracer.start_as_current_span("saved_query.resolve_source_tables")
    def get_s3_tables(self, database=None):
        from posthog.hogql.context import HogQLContext
        from posthog.hogql.database.database import Database
        from posthog.hogql.parser import parse_select
        from posthog.hogql.query import create_default_modifiers_for_team
        from posthog.hogql.resolver import resolve_types

        from posthog.models.property.util import S3TableVisitor

        context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=create_default_modifiers_for_team(self.team),
            # Internal saved-query resolution (no user); bypass warehouse HogQL access control.
            database=database or Database.create_for(self.team.pk, bypass_warehouse_access_control=True),
        )

        node = parse_select(self.sql)
        resolved_node = resolve_types(node, context, dialect="clickhouse")

        table_collector = S3TableVisitor()
        table_collector.visit(resolved_node)

        return list(table_collector.tables)

    @property
    def folder_path(self):
        return f"team_{self.team_id}_model_{self.id.hex}/modeling"

    @property
    def normalized_name(self):
        return NamingConvention.normalize_identifier(self.name)

    @property
    def storage_name(self) -> str:
        """The last segment of this model's storage path.

        A materialized model keeps the segment its backing table was first written under, so that a
        rename does not point the next run at an empty location and rebuild the table.
        """
        table = self.table if self.table_id is not None else None
        if table is not None and not table.deleted and self.folder_path in table.url_pattern:
            return table.url_pattern.rstrip("/").rsplit("/", 1)[-1]
        return self.normalized_name

    @property
    def url_pattern(self):
        if settings.USE_LOCAL_SETUP:
            parsed = urlparse(settings.BUCKET_URL)
            bucket_name = parsed.netloc

            return f"http://{settings.DATAWAREHOUSE_BUCKET_DOMAIN}/{bucket_name}/team_{self.team.pk}_model_{self.id.hex}/modeling/{self.storage_name}"

        return f"https://{settings.DATAWAREHOUSE_BUCKET_DOMAIN}/dlt/team_{self.team.pk}_model_{self.id.hex}/modeling/{self.storage_name}"

    def hogql_definition(
        self, modifiers: Optional["HogQLQueryModifiers"] = None
    ) -> Union[
        SavedQuery,
        HogQLDataWarehouseTable,
        DirectPostgresTable,
        DirectMySQLTable,
        DirectSnowflakeTable,
        DirectRedshiftTable,
        DirectClickHouseTable,
        DirectMotherDuckTable,
        DirectTrinoTable,
    ]:
        """The HogQL table for this view. When the row was fetched without `query`, the returned
        view loads its SQL on first read instead of when Django would load the deferred field."""
        if (
            self.table is not None
            and self.table.team_id == self.team_id
            and self.table.columns
            and self.is_materialized
            and modifiers is not None
            and modifiers.useMaterializedViews
        ):
            table = self.table.hogql_definition(modifiers)
            if isinstance(table, S3Table):
                table.saved_query_id = str(self.id)
            return table

        # Currently only storing metadata related to the managed viewset, but we can expand this in the future
        # This is basically just a bag of props that can be used by other methods to properly identify this query
        definition: dict[str, Any] = {
            "id": str(self.id),
            "name": self.name,
            "fields": self.hogql_fields(),
            "metadata": self.managed_viewset.to_saved_query_metadata(self.name) if self.managed_viewset else {},
        }
        if "query" in self.get_deferred_fields():
            return SavedQuery.with_deferred_query(load_queries=TeamSavedQueryLoader(team_id=self.team_id), **definition)
        return SavedQuery(query=self.sql, **definition)

    def hogql_fields(self) -> dict[str, FieldOrTable]:
        """The HogQL fields this view exposes, built from the stored column types.

        Split out of `hogql_definition` so a caller that needs the fields alone, such as the views
        list page, reads neither the stored SQL body nor the materialized table row.
        """
        columns = self.columns or {}
        fields: dict[str, FieldOrTable] = {}

        for column, type in reconstruct_ordered_columns(columns, self.column_order):
            # Support for 'old' style columns
            if isinstance(type, str):
                clickhouse_type = type
            elif isinstance(type, dict):
                clickhouse_type = type["clickhouse"]
            else:
                raise Exception(f"Unknown column type: {type}")  # Never reached

            if clickhouse_type.startswith("Nullable("):
                clickhouse_type = clickhouse_type.replace("Nullable(", "")[:-1]

            # TODO: remove when addressed https://github.com/ClickHouse/ClickHouse/issues/37594
            if clickhouse_type.startswith("Array("):
                clickhouse_type = remove_named_tuples(clickhouse_type)

            # Support for 'old' style columns
            if isinstance(type, str):
                hogql_type_str = clickhouse_type.partition("(")[0]
                fields[column] = LEGACY_CLICKHOUSE_HOGQL_MAPPING[hogql_type_str](name=column)
            elif isinstance(type, dict):
                fields[column] = STR_TO_HOGQL_MAPPING[type["hogql"]](name=column)
            else:
                raise Exception(f"Unknown column type: {type}")  # Never reached

            field = fields[column]
            if isinstance(field, DecimalDatabaseField):
                field.scale = clickhouse_decimal_scale(clickhouse_type)

        return fields


def _bound_sql(sql: str | None) -> str:
    if sql is None:
        raise Exception("Saved query is missing a query definition")
    return bind_window_start_sql(sql)


def view_engine_annotations() -> dict[str, Expression]:
    """Annotations that let `ViewEngine.from_annotated` read a row's engine when its `query` is deferred."""
    return {name: KeyTransform(key, "query") for key, name in VIEW_ENGINE_ANNOTATIONS.items()}


@frozen
class TeamSavedQueryLoader:
    team_id: int

    def __call__(self, saved_query_ids: list[str]) -> dict[str, str]:
        rows = (
            DataWarehouseSavedQuery.objects.filter(team_id=self.team_id, id__in=saved_query_ids)
            .exclude(deleted=True)
            .annotate(stored_sql=KeyTextTransform("query", "query"))
            .values_list("id", "stored_sql")
        )
        # A row with no SQL is left out, so only the queries that read that view fail, not the whole batch.
        return {str(saved_query_id): bind_window_start_sql(sql) for saved_query_id, sql in rows if sql is not None}


@database_sync_to_async
def aget_saved_query_by_id(saved_query_id: str, team_id: int) -> DataWarehouseSavedQuery | None:
    return (
        DataWarehouseSavedQuery.objects.select_related("team", "table")
        .exclude(deleted=True)
        .get(id=saved_query_id, team_id=team_id)
    )


@database_sync_to_async
def asave_saved_query(saved_query: DataWarehouseSavedQuery) -> None:
    saved_query.save()


@database_sync_to_async
def aget_table_by_saved_query_id(saved_query_id: str, team_id: int):
    return DataWarehouseSavedQuery.objects.exclude(deleted=True).get(id=saved_query_id, team_id=team_id).table
