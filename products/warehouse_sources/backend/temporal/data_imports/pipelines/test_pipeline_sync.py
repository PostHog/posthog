import uuid
from datetime import UTC, datetime

import pytest
import time_machine
from posthog.test.base import BaseTest, NonAtomicBaseTest
from unittest.mock import MagicMock, patch

from django.db import OperationalError, connections, transaction

from asgiref.sync import async_to_sync
from clickhouse_driver.errors import ServerException
from parameterized import parameterized

from posthog.dataclasses import frozen
from posthog.models import OrganizationMembership, Team, User

from products.access_control.backend.facade.api import access_rules
from products.access_control.backend.facade.testing import create_access_control
from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    SCHEMA_SELF_MANAGED_TABLE_METADATA_KEY,
    ExternalDataSchema,
    SelfManagedTableRef,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import HISTORY_TABLE_OPTION, DataWarehouseTable
from products.warehouse_sources.backend.self_managed_access import MIGRATION_MARKER_KEY, AdoptionAccessError
from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import HISTORY_NAMING, LEGACY_HISTORY_NAMING
from products.warehouse_sources.backend.temporal.data_imports.cdc.history_table import (
    HistoryTableNameTakenError,
    history_naming,
)
from products.warehouse_sources.backend.temporal.data_imports.history_access_rules import (
    PENDING_COPY_KEY,
    registered_history_table,
    request_access_rules_copy,
    run_pending_access_rules_copy,
)
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import (
    build_table_name,
    resolve_table_and_folder_names,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
    REGISTERED_SCHEMA_FINGERPRINT_KEY,
    _refresh_cumulative_row_count,
    merge_columns,
    register_cdc_companion_table,
    relink_orphan_table,
    update_last_synced_at,
    validate_schema_and_update_table,
)
from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import (
    QueryFolderPointerHistory,
    advance_query_folder_pointer,
)
from products.warehouse_sources.backend.types import (
    DataWarehouseTableCreatedVia,
    DataWarehouseTableFormat,
    ExternalDataJobStatus,
)

_PIPELINE_SYNC_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync"
_DB_RETRY_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.common.db_retry"
_TABLE_MODULE = "products.warehouse_sources.backend.models.table"
_SELF_MANAGED_URL = "https://exports.s3.us-east-1.amazonaws.com/orders/*.csv"


class TestResolveTableAndFolderNames:
    @parameterized.expand(
        [
            # Stripe CamelCase: folder snake_cases, but the table keeps the only-lowercased raw name.
            (
                "stripe_camelcase",
                "BalanceTransaction",
                "balance_transaction",
                "BalanceTransaction",
                "balance_transaction",
            ),
            (
                "stripe_compound",
                "CustomerBalanceTransaction",
                "customer_balance_transaction",
                "CustomerBalanceTransaction",
                "customer_balance_transaction",
            ),
            # Already snake_case: table and folder match.
            ("plain_snake", "charge", "charge", "charge", "charge"),
            # Native multi-schema (never migrated): dotted name drives the table, folder snake_cases the dot.
            ("native_multi_schema", "public.orders", "public_orders", "public.orders", "public_orders"),
            # Legacy migrated row: folder is pinned to the original (differs from normalize(name)),
            # so the table anchors to the pinned folder, not the qualified name.
            ("legacy_pinned", "public.users", "users", "users", "users"),
            # No folder set: behaves like a plain row, table from the raw name.
            ("no_folder", "BalanceTransaction", None, "BalanceTransaction", "balance_transaction"),
        ]
    )
    def test_resolve(
        self, _name: str, schema_name: str, resolved_folder: str | None, exp_table: str, exp_folder: str
    ) -> None:
        names = resolve_table_and_folder_names(schema_name, resolved_folder)
        assert names.table_storage_name == exp_table
        assert names.folder_name == exp_folder

    def test_table_name_unchanged_for_camelcase_source(self) -> None:
        # The regression guard: a populated (snake_cased) folder must NOT rename the HogQL table.
        source = ExternalDataSource(source_type="Stripe", prefix="")
        names = resolve_table_and_folder_names("BalanceTransaction", "balance_transaction")
        assert build_table_name(source, names.table_storage_name) == "stripe_balancetransaction"

    @parameterized.expand(
        [
            # Repo-qualified GitHub rows: the slash must flatten (it's not a valid identifier
            # char anywhere downstream) while the dot dunders like SQL multi-schema — yielding
            # HogQL `github.posthog_posthog__issues`. A bare slash surviving here produces an
            # unqueryable table name.
            ("github_qualified", "GitHub", "posthog/posthog.issues", "github_posthog_posthog__issues"),
            ("github_legacy_bare", "GitHub", "issues", "github_issues"),
            ("github_dotted_repo", "GitHub", "posthog/next.js.issues", "github_posthog_next__js__issues"),
        ]
    )
    def test_build_table_name_flattens_repo_qualifiers(
        self, _name: str, source_type: str, schema_name: str, expected: str
    ) -> None:
        source = ExternalDataSource(source_type=source_type, prefix="")
        names = resolve_table_and_folder_names(schema_name, None)
        assert build_table_name(source, names.table_storage_name) == expected


class TestRefreshCumulativeRowCount:
    @parameterized.expand(
        [
            ("counts_the_files_without_a_log_count", None, 42, True),
            ("uses_the_log_count", 40_000_000, 40_000_000, False),
            ("uses_a_log_count_of_zero", 0, 0, False),
        ]
    )
    def test_updates_row_count(self, _name: str, live_row_count: int | None, expected: int, counts_files: bool) -> None:
        table = MagicMock(row_count=1)
        table.get_count.return_value = 42

        _refresh_cumulative_row_count(table, MagicMock(), "orders (schema-1)", live_row_count)

        assert table.row_count == expected
        assert table.get_count.called is counts_files

    def test_keeps_previous_row_count_when_get_count_fails(self) -> None:
        # get_count() raises when both the chdb and ClickHouse-cluster reads of the S3 dataset
        # time out on a large table. That's a display stat, not the synced data — it must not
        # propagate and fail the whole table registration for an otherwise-successful sync.
        table = MagicMock(row_count=7)
        table.get_count.side_effect = Exception(
            "Reading the files from your storage bucket took too long and the query was cancelled."
        )
        logger = MagicMock()

        _refresh_cumulative_row_count(table, logger, "orders (schema-1)")

        assert table.row_count == 7
        logger.warning.assert_called_once()


def _register_companion_sync(
    run_id: str,
    team_id: int,
    schema_id: uuid.UUID,
    resource_name: str,
    row_count: int,
    table_format: DataWarehouseTableFormat,
    queryable_folder: str,
    table_schema_dict: dict[str, str] | None = None,
    set_as_schema_table: bool = False,
) -> None:
    """Synchronous version of register_cdc_companion_table for testing.

    Mirrors the inner _register() logic without the async/database_sync_to_async_pool wrapper.
    """
    if row_count == 0:
        return

    job = ExternalDataJob.objects.prefetch_related("pipeline").get(pk=run_id)
    normalized_resource_name = NamingConvention.normalize_identifier(resource_name)
    companion_table_name = build_table_name(job.pipeline, resource_name)
    new_url_pattern = job.url_pattern_by_schema(normalized_resource_name)

    table_params = {
        "name": companion_table_name,
        "format": table_format,
        "url_pattern": new_url_pattern,
        "team_id": team_id,
        "row_count": row_count,
        "queryable_folder": queryable_folder,
    }

    companion_table: DataWarehouseTable | None = DataWarehouseTable.objects.filter(
        team_id=team_id,
        name=companion_table_name,
        external_data_source_id=job.pipeline.id,
        deleted=False,
    ).first()

    if companion_table:
        companion_table.format = table_format
        companion_table.url_pattern = new_url_pattern
        companion_table.queryable_folder = queryable_folder
        companion_table.row_count = companion_table.get_count()
        companion_table.save(update_fields=["format", "url_pattern", "queryable_folder", "row_count"])
    else:
        companion_table = DataWarehouseTable.objects.create(external_data_source_id=job.pipeline.id, **table_params)

    raw_db_columns = companion_table.get_columns()
    db_columns = {key: str(column.get("clickhouse", "")) for key, column in raw_db_columns.items()}
    existing_columns = companion_table.columns or {}
    columns = merge_columns(db_columns, table_schema_dict or {}, existing_columns)

    with transaction.atomic():
        companion_table.columns = columns
        companion_table.save(update_fields=["columns"])

        if set_as_schema_table:
            ExternalDataSchema.objects.filter(id=schema_id, team_id=team_id).update(table=companion_table)


class TestRegisterCDCCompanionTable(BaseTest):
    def _create_source_and_job(self) -> tuple[ExternalDataSource, ExternalDataJob, ExternalDataSchema]:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        schema = ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source=source,
        )
        job = ExternalDataJob.objects.create(
            team_id=self.team.pk,
            pipeline=source,
            schema=schema,
            status=ExternalDataJobStatus.RUNNING,
            rows_synced=0,
        )
        return source, job, schema

    @patch.object(DataWarehouseTable, "get_columns", return_value={})
    @patch.object(DataWarehouseTable, "get_count", return_value=100)
    def test_creates_companion_table(self, _mock_count, _mock_cols):
        source, job, schema = self._create_source_and_job()

        _register_companion_sync(
            run_id=str(job.id),
            team_id=self.team.pk,
            schema_id=schema.id,
            resource_name="orders_cdc",
            row_count=100,
            table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
            queryable_folder="s3://bucket/cdc_folder",
            table_schema_dict={"id": "Int64", "name": "String"},
        )

        companion = DataWarehouseTable.objects.filter(
            team_id=self.team.pk,
            external_data_source_id=source.pk,
            deleted=False,
        ).exclude(id__in=[schema.table_id] if schema.table_id else [])

        assert companion.count() == 1
        table = companion.first()
        assert table is not None
        assert table.name.endswith("orders_cdc")
        assert table.queryable_folder == "s3://bucket/cdc_folder"

    @patch.object(DataWarehouseTable, "get_columns", return_value={})
    @patch.object(DataWarehouseTable, "get_count", return_value=200)
    def test_updates_existing_companion_table(self, _mock_count, _mock_cols):
        source, job, schema = self._create_source_and_job()

        _register_companion_sync(
            run_id=str(job.id),
            team_id=self.team.pk,
            schema_id=schema.id,
            resource_name="orders_cdc",
            row_count=100,
            table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
            queryable_folder="s3://bucket/cdc_folder_v1",
        )

        _register_companion_sync(
            run_id=str(job.id),
            team_id=self.team.pk,
            schema_id=schema.id,
            resource_name="orders_cdc",
            row_count=200,
            table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
            queryable_folder="s3://bucket/cdc_folder_v2",
        )

        companions = DataWarehouseTable.objects.filter(
            team_id=self.team.pk,
            external_data_source_id=source.pk,
            deleted=False,
        ).exclude(id__in=[schema.table_id] if schema.table_id else [])

        assert companions.count() == 1
        table = companions.first()
        assert table is not None
        assert table.queryable_folder == "s3://bucket/cdc_folder_v2"

    @patch.object(DataWarehouseTable, "get_columns", return_value={})
    @patch.object(DataWarehouseTable, "get_count", return_value=50)
    def test_set_as_schema_table_links_companion_to_schema(self, _mock_count, _mock_cols):
        source, job, schema = self._create_source_and_job()
        assert schema.table is None

        _register_companion_sync(
            run_id=str(job.id),
            team_id=self.team.pk,
            schema_id=schema.id,
            resource_name="orders_cdc",
            row_count=50,
            table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
            queryable_folder="s3://bucket/cdc_folder",
            set_as_schema_table=True,
        )

        schema.refresh_from_db()
        table_name = getattr(schema.table, "name", None)
        assert table_name is not None
        assert table_name.endswith("orders_cdc")

    def test_skips_zero_rows(self):
        source, job, schema = self._create_source_and_job()

        _register_companion_sync(
            run_id=str(job.id),
            team_id=self.team.pk,
            schema_id=schema.id,
            resource_name="orders_cdc",
            row_count=0,
            table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
            queryable_folder="s3://bucket/cdc_folder",
        )

        companions = DataWarehouseTable.objects.filter(
            team_id=self.team.pk,
            external_data_source_id=source.pk,
            deleted=False,
        )
        assert companions.count() == 0


_HISTORY_ACCESS_RULES_MODULE = "products.warehouse_sources.backend.temporal.data_imports.history_access_rules"


@frozen
class _WaitingCopy:
    source: ExternalDataSource
    schema: ExternalDataSchema
    job: ExternalDataJob


@frozen
class _SeenFromOutside:
    schema_locked: bool
    table_visible: bool


def _schema_waiting_for_a_history_copy(team: Team, mode: str, request: bool = True) -> _WaitingCopy:
    source = ExternalDataSource.objects.create(
        source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=team, source_type="Postgres"
    )
    table = DataWarehouseTable.objects.create(
        team=team, name="postgres_orders", format="DeltaS3Wrapper", url_pattern="s3://b/o", external_data_source=source
    )
    schema = ExternalDataSchema.objects.create(
        name="orders",
        team=team,
        source=source,
        table=table,
        sync_type=ExternalDataSchema.SyncType.CDC,
        sync_type_config={"cdc_table_mode": mode},
    )
    create_access_control(team_id=team.pk, resource="warehouse_table", resource_id=str(table.id), access_level="none")
    if request:
        organization_admin = User.objects.create_and_join(
            team.organization, "admin@example.com", "testtest", level=OrganizationMembership.Level.ADMIN
        )
        request_access_rules_copy(schema, organization_admin)
    job = ExternalDataJob.objects.create(
        team=team, pipeline=source, schema=schema, status=ExternalDataJobStatus.RUNNING, rows_synced=10
    )
    return _WaitingCopy(source=source, schema=schema, job=job)


def _register_history_table(team: Team, schema: ExternalDataSchema, job: ExternalDataJob, mode: str) -> None:
    with (
        patch.object(DataWarehouseTable, "get_columns", return_value={}),
        patch.object(DataWarehouseTable, "get_count", return_value=100),
    ):
        async_to_sync(register_cdc_companion_table)(
            run_id=str(job.id),
            team_id=team.pk,
            schema_id=schema.id,
            resource_name="orders_history",
            row_count=100,
            table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
            queryable_folder="orders_history__query_a",
            table_schema_dict={
                "id": "Int64",
                HISTORY_NAMING.valid_from: "DateTime",
                HISTORY_NAMING.valid_to: "DateTime",
            },
            set_as_schema_table=mode == "cdc_only",
        )


def _seen_from_another_connection(schema_id: uuid.UUID, table_id: uuid.UUID) -> _SeenFromOutside:
    """Whether another connection finds the schema row locked, and whether it can see the table."""
    other = connections.create_connection("default")
    try:
        with other.cursor() as cursor:
            try:
                cursor.execute(
                    f"SELECT id FROM {ExternalDataSchema._meta.db_table} WHERE id = %s FOR UPDATE NOWAIT",
                    [str(schema_id)],
                )
                locked = False
            except OperationalError:
                locked = True
        with other.cursor() as cursor:
            cursor.execute(f"SELECT count(*) FROM {DataWarehouseTable._meta.db_table} WHERE id = %s", [str(table_id)])
            visible = cursor.fetchone()[0] > 0
        return _SeenFromOutside(schema_locked=locked, table_visible=visible)
    finally:
        other.close()


# transaction=True: the real async function (not the sync mirror above) writes from the async thread
# pool (database_sync_to_async_pool), which can't see an atomic TestCase's uncommitted rows.
@pytest.mark.django_db(transaction=True)
class TestRegisterCdcCompanionTableStamp:
    def test_stamps_the_companion_folder_activation_on_the_schema(self, team):
        # The companion table shares the schema row with the snapshot table, so its stamp has to land
        # under its own folder name or the snapshot's publish step would read the wrong flip time.
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=team, source_type="Postgres"
        )
        schema = ExternalDataSchema.objects.create(name="orders", team=team, source=source)
        job = ExternalDataJob.objects.create(
            team=team, pipeline=source, schema=schema, status=ExternalDataJobStatus.RUNNING, rows_synced=10
        )

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=100),
        ):
            async_to_sync(register_cdc_companion_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                resource_name="orders_cdc",
                row_count=100,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="orders_cdc__query_a",
            )

        schema.refresh_from_db()
        history = QueryFolderPointerHistory.from_config(schema.sync_type_config, "orders_cdc__query")
        assert history is not None
        assert history.active == "orders_cdc__query_a"
        assert history.active_job_id == str(job.id)

    @pytest.mark.parametrize(
        ("resource_name", "validity", "expected"),
        [
            pytest.param("orders_history", HISTORY_NAMING, HISTORY_NAMING, id="new_table"),
            pytest.param("orders_cdc", LEGACY_HISTORY_NAMING, LEGACY_HISTORY_NAMING, id="legacy_table"),
        ],
    )
    def test_the_next_run_reads_the_naming_the_table_was_created_with(self, team, resource_name, validity, expected):
        # Without the stamp, the next run would take its own `_history` table for another table's.
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=team, source_type="Postgres"
        )
        schema = ExternalDataSchema.objects.create(name="orders", team=team, source=source)
        job = ExternalDataJob.objects.create(
            team=team, pipeline=source, schema=schema, status=ExternalDataJobStatus.RUNNING, rows_synced=10
        )

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=100),
        ):
            async_to_sync(register_cdc_companion_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                resource_name=resource_name,
                row_count=100,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder=f"{resource_name}__query_a",
                table_schema_dict={"id": "Int64", validity.valid_from: "DateTime", validity.valid_to: "DateTime"},
            )

        assert history_naming(ExternalDataSchema.objects.get(id=schema.id)) == expected

    @pytest.mark.parametrize("mode", ["both", "cdc_only"])
    def test_registering_the_history_table_runs_a_copy_of_access_rules_that_waits(self, team, mode):
        waiting = _schema_waiting_for_a_history_copy(team, mode)

        _register_history_table(team, waiting.schema, waiting.job, mode)

        history = DataWarehouseTable.objects.get(team=team, name=build_table_name(waiting.source, "orders_history"))
        history_rules = {
            (rule.access_level, rule.organization_member_id)
            for rule in access_rules(team_id=team.pk, resources=["warehouse_table"])
            if rule.resource_id == str(history.id)
        }
        assert history_rules == {("none", None)}
        assert PENDING_COPY_KEY not in (ExternalDataSchema.objects.get(id=waiting.schema.id).sync_type_config or {})

    def test_a_new_history_table_commits_with_its_access_rules(self, team):
        waiting = _schema_waiting_for_a_history_copy(team, "both")
        seen_from_outside: list[_SeenFromOutside] = []

        def copy_while_watching(schema_id, team_id, history_table):
            seen_from_outside.append(_seen_from_another_connection(schema_id, history_table.id))
            run_pending_access_rules_copy(schema_id, team_id, history_table)

        with patch(f"{_PIPELINE_SYNC_MODULE}.run_pending_access_rules_copy", side_effect=copy_while_watching):
            _register_history_table(team, waiting.schema, waiting.job, "both")

        assert seen_from_outside == [_SeenFromOutside(schema_locked=True, table_visible=False)]

    def test_a_new_history_table_is_not_kept_when_its_access_rules_cannot_be_written(self, team):
        waiting = _schema_waiting_for_a_history_copy(team, "both")

        with (
            patch(f"{_HISTORY_ACCESS_RULES_MODULE}.copy_object_access_rules", side_effect=OperationalError("down")),
            patch(f"{_HISTORY_ACCESS_RULES_MODULE}.replace_object_access_rules", side_effect=OperationalError("down")),
            pytest.raises(OperationalError),
        ):
            _register_history_table(team, waiting.schema, waiting.job, "both")

        history_name = build_table_name(waiting.source, "orders_history")
        assert not DataWarehouseTable.objects.filter(team=team, name=history_name).exists()

    def test_a_new_history_table_is_denied_when_its_original_table_is_gone(self, team):
        waiting = _schema_waiting_for_a_history_copy(team, "both")
        assert waiting.schema.table_id is not None
        DataWarehouseTable.objects.filter(id=waiting.schema.table_id).update(deleted=True)

        _register_history_table(team, waiting.schema, waiting.job, "both")

        history = DataWarehouseTable.objects.get(team=team, name=build_table_name(waiting.source, "orders_history"))
        history_rules = {
            (rule.access_level, rule.organization_member_id)
            for rule in access_rules(team_id=team.pk, resources=["warehouse_table"])
            if rule.resource_id == str(history.id)
        }
        assert history_rules == {("none", None)}
        assert PENDING_COPY_KEY not in (ExternalDataSchema.objects.get(id=waiting.schema.id).sync_type_config or {})

    def test_an_overlapping_first_registration_reuses_the_history_table(self, team):
        waiting = _schema_waiting_for_a_history_copy(team, "both")
        history_name = build_table_name(waiting.source, "orders_history")
        real_filter = DataWarehouseTable.objects.filter
        lookups = 0

        def first_lookup_misses(*args, **kwargs):
            # The registration's first lookup runs before another registration commits the table.
            nonlocal lookups
            if kwargs.get("name") == history_name:
                lookups += 1
                if lookups == 1:
                    return real_filter(*args, **kwargs).none()
            return real_filter(*args, **kwargs)

        _register_history_table(team, waiting.schema, waiting.job, "both")
        with patch.object(DataWarehouseTable.objects, "filter", side_effect=first_lookup_misses):
            _register_history_table(team, waiting.schema, waiting.job, "both")

        assert DataWarehouseTable.objects.filter(team=team, name=history_name, deleted=False).count() == 1

    def test_a_copy_request_holds_the_schema_lock_while_it_checks_for_the_history_table(self, team):
        organization_admin = User.objects.create_and_join(
            team.organization, "requester@example.com", "testtest", level=OrganizationMembership.Level.ADMIN
        )
        schema = _schema_waiting_for_a_history_copy(team, "both", request=False).schema
        locked_during_check: list[bool] = []

        def check_while_watching(table):
            locked_during_check.append(_seen_from_another_connection(schema.id, table.id).schema_locked)
            return registered_history_table(table)

        with patch(f"{_HISTORY_ACCESS_RULES_MODULE}.registered_history_table", side_effect=check_while_watching):
            request_access_rules_copy(schema, organization_admin)

        assert locked_during_check == [True]

    def test_does_not_take_the_record_of_a_source_table_with_the_history_name(self, team):
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=team, source_type="Postgres"
        )
        schema = ExternalDataSchema.objects.create(name="orders", team=team, source=source)
        sibling_table = DataWarehouseTable.objects.create(
            team=team,
            name=build_table_name(source, "orders_cdc"),
            format=DataWarehouseTableFormat.DeltaS3Wrapper,
            url_pattern="s3://bucket/orders_cdc__query_a",
            external_data_source=source,
        )
        ExternalDataSchema.objects.create(name="orders_cdc", team=team, source=source, table=sibling_table)
        job = ExternalDataJob.objects.create(
            team=team, pipeline=source, schema=schema, status=ExternalDataJobStatus.RUNNING, rows_synced=10
        )

        with pytest.raises(HistoryTableNameTakenError):
            async_to_sync(register_cdc_companion_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                resource_name="orders_cdc",
                row_count=100,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="orders_cdc__query_b",
            )

        sibling_table.refresh_from_db()
        assert (sibling_table.url_pattern, sibling_table.is_history_table) == ("s3://bucket/orders_cdc__query_a", False)

    def test_records_the_companion_size_on_the_companion_table(self, team):
        # In `both` mode the schema's table is the snapshot table. The companion size must land on
        # the companion's own record, for a new record and for an existing one.
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=team, source_type="Postgres"
        )
        schema = ExternalDataSchema.objects.create(name="orders", team=team, source=source)
        job = ExternalDataJob.objects.create(
            team=team, pipeline=source, schema=schema, status=ExternalDataJobStatus.RUNNING, rows_synced=10
        )

        for live_size_mib in (3.0, 5.0):
            with (
                patch.object(DataWarehouseTable, "get_columns", return_value={}),
                patch.object(DataWarehouseTable, "get_count", return_value=100),
            ):
                async_to_sync(register_cdc_companion_table)(
                    run_id=str(job.id),
                    team_id=team.pk,
                    schema_id=schema.id,
                    resource_name="orders_cdc",
                    row_count=100,
                    table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                    queryable_folder="orders_cdc__query_a",
                    live_size_mib=live_size_mib,
                )

        companion = DataWarehouseTable.objects.get(team_id=team.pk, external_data_source_id=source.pk, deleted=False)
        job.refresh_from_db()
        assert companion.size_in_s3_mib == 5.0
        assert job.storage_delta_mib == 5.0
        # The catalog reads this marker to hide the capture columns.
        assert companion.options[HISTORY_TABLE_OPTION] is True


# transaction=True: validate_schema_and_update_table writes to the DB from the async thread pool
# (database_sync_to_async_pool), which can't see an atomic TestCase's uncommitted rows.
@pytest.mark.django_db(transaction=True)
class TestValidateSchemaAndUpdateTable:
    def _schema_and_job(self, team) -> tuple[ExternalDataSchema, ExternalDataJob]:
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), team=team, source_type="Postgres"
        )
        schema = ExternalDataSchema.objects.create(name="orders", team=team, source=source)
        job = ExternalDataJob.objects.create(
            team=team, pipeline=source, schema=schema, status=ExternalDataJobStatus.RUNNING, rows_synced=10
        )
        return schema, job

    def test_delta_table_with_no_committed_files_does_not_crash_the_sync(self, team):
        # A Delta table can pass load.py's "does a table exist" check while still having zero
        # committed add-file actions (e.g. an incremental run that wrote no new rows). ClickHouse then
        # raises DELTA_KERNEL_ERROR ("No files in log segment") when get_columns() tries to DESCRIBE
        # it. This must be tolerated like the sibling CANNOT_EXTRACT_TABLE_STRUCTURE (636) case rather
        # than crash the whole sync activity - regression for a real production failure where it did.
        schema, job = self._schema_and_job(team)
        no_files_error = ServerException(
            "DB::Exception: Received DeltaLake kernel error GenericError: Generic delta kernel error: "
            "No files in log segment (in snapshot).",
            code=742,
        )

        with (
            patch(f"{_TABLE_MODULE}.sync_execute", side_effect=no_files_error),
            patch(f"{_TABLE_MODULE}.time.sleep"),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=10,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="s3://bucket/orders",
            )

        schema.refresh_from_db()
        # get_columns() failing means the table never gets linked to the schema or given columns -
        # but critically, the sync activity itself must survive rather than crash the whole run.
        assert schema.table is None
        table = DataWarehouseTable.objects.get(external_data_source=schema.source, deleted=False)
        assert not table.columns
        assert table.created_via == DataWarehouseTableCreatedVia.SOURCE

    def _linked_table(
        self,
        team: Team,
        schema: ExternalDataSchema,
        job: ExternalDataJob,
        *,
        queryable_folder: str,
        storage_name: str | None = None,
    ) -> DataWarehouseTable:
        names = resolve_table_and_folder_names(schema.name, schema.resolved_s3_folder_name)
        table = DataWarehouseTable.objects.create(
            name=build_table_name(job.pipeline, storage_name or names.table_storage_name),
            format=DataWarehouseTableFormat.DeltaS3Wrapper,
            url_pattern="s3://bucket/orders_v1/*.parquet",
            team=team,
            row_count=100,
            queryable_folder=queryable_folder,
            external_data_source=schema.source,
            created_via=DataWarehouseTableCreatedVia.SOURCE,
        )
        schema.table = table
        schema.save()
        return table

    def test_zero_reported_row_count_still_repoints_existing_table(self, team):
        # The v3 load consumer can report row_count 0 on a redelivered final batch after a real write.
        # An existing table must then be repointed at the freshly published files, not stranded on the
        # previous queryable_folder - stranding it serves stale data under a green sync.
        schema, job = self._schema_and_job(team)
        table = self._linked_table(team, schema, job, queryable_folder="s3://bucket/orders_v1")

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=0,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="s3://bucket/orders_v2",
            )

        table.refresh_from_db()
        assert table.queryable_folder == "s3://bucket/orders_v2"
        # A reported 0 must not zero a table that was just republished.
        assert table.row_count == 150

    @pytest.mark.parametrize(
        "table_exists,sync_type,live_row_count,expected_row_count,counts_files",
        [
            pytest.param(
                False, ExternalDataSchema.SyncType.FULL_REFRESH, 1_200, 1_200, False, id="first_sync_full_refresh"
            ),
            pytest.param(
                False, ExternalDataSchema.SyncType.INCREMENTAL, 1_200, 1_200, False, id="first_sync_incremental"
            ),
            pytest.param(True, ExternalDataSchema.SyncType.FULL_REFRESH, 1_200, 1_200, False, id="later_full_refresh"),
            pytest.param(
                True,
                ExternalDataSchema.SyncType.FULL_REFRESH,
                None,
                200,
                False,
                id="full_refresh_falls_back_to_run_count",
            ),
            pytest.param(
                True,
                ExternalDataSchema.SyncType.INCREMENTAL,
                None,
                5_000,
                True,
                id="incremental_falls_back_to_file_count",
            ),
        ],
    )
    def test_stores_the_delta_log_count_and_never_counts_the_files_of_a_full_refresh(
        self, team, table_exists, sync_type, live_row_count, expected_row_count, counts_files
    ):
        schema, job = self._schema_and_job(team)
        schema.sync_type = sync_type
        schema.save()
        if table_exists:
            self._linked_table(team, schema, job, queryable_folder="s3://bucket/orders_v1")

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=5_000) as get_count,
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=200,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="s3://bucket/orders_v2",
                live_row_count=live_row_count,
            )

        assert get_count.called is counts_files
        schema.refresh_from_db()
        assert schema.table is not None
        assert schema.table.row_count == expected_row_count

    @pytest.mark.parametrize(
        "previous_size_mib,live_size_mib,expected_size_mib,expected_delta_mib",
        [
            pytest.param("no_table", 12.5, 12.5, 12.5, id="new_table"),
            pytest.param(None, 12.5, 12.5, 12.5, id="table_without_a_size"),
            pytest.param(10.0, 12.5, 12.5, 2.5, id="growth"),
            pytest.param(10.0, 4.0, 4.0, -6.0, id="smaller_after_compaction_or_full_refresh"),
            pytest.param(10.0, 0.0, 0.0, -10.0, id="emptied_table"),
            pytest.param(10.0, None, 10.0, 0, id="no_size_from_the_log_keeps_the_recorded_size"),
        ],
    )
    def test_records_the_published_size_and_the_storage_change_of_the_job(
        self, team, previous_size_mib, live_size_mib, expected_size_mib, expected_delta_mib
    ):
        # Billing and the s3Cluster threshold read size_in_s3_mib. A missing size must not become 0,
        # and a second registration for the same job (a redelivered final batch) must not erase the
        # storage change that the first one recorded.
        schema, job = self._schema_and_job(team)
        if previous_size_mib != "no_table":
            table = self._linked_table(team, schema, job, queryable_folder="s3://bucket/orders_v1")
            DataWarehouseTable.objects.filter(id=table.id).update(size_in_s3_mib=previous_size_mib)

        for _ in range(2):
            with (
                patch.object(DataWarehouseTable, "get_columns", return_value={}),
                patch.object(DataWarehouseTable, "get_count", return_value=150),
            ):
                async_to_sync(validate_schema_and_update_table)(
                    run_id=str(job.id),
                    team_id=team.pk,
                    schema_id=schema.id,
                    row_count=10,
                    table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                    queryable_folder="s3://bucket/orders_v2",
                    live_size_mib=live_size_mib,
                )

        schema.refresh_from_db()
        job.refresh_from_db()
        assert schema.table is not None
        assert schema.table.size_in_s3_mib == expected_size_mib
        assert job.storage_delta_mib == expected_delta_mib

    def _self_managed_table(self, team: Team, schema: ExternalDataSchema, **fields: object) -> DataWarehouseTable:
        credential = DataWarehouseCredential.objects.create(access_key="AKIAEXAMPLE", access_secret="secret", team=team)
        table = DataWarehouseTable.objects.create(
            name="Raw_Orders",
            format=DataWarehouseTableFormat.CSVWithNames,
            url_pattern=_SELF_MANAGED_URL,
            team=team,
            credential=credential,
            options={"csv_allow_double_quotes": False, "kept": 1},
            columns={"Order ID": {"clickhouse": "Nullable(Int64)", "hogql": "IntegerDatabaseField"}},
        )
        ref = SelfManagedTableRef(table_id=str(table.id), url_pattern=table.url_pattern, format=table.format)
        schema.sync_type_config = {"schema_metadata": {SCHEMA_SELF_MANAGED_TABLE_METADATA_KEY: ref.to_metadata()}}
        schema.save()
        if fields:
            DataWarehouseTable.raw_objects.filter(pk=table.pk).update(**fields)
            table.refresh_from_db()
        return table

    def _publish(self, team: Team, schema: ExternalDataSchema, job: ExternalDataJob, row_count: int = 10) -> None:
        async_to_sync(validate_schema_and_update_table)(
            run_id=str(job.id),
            team_id=team.pk,
            schema_id=schema.id,
            row_count=row_count,
            table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
            queryable_folder="raw_orders__query_a",
            live_size_mib=3.0,
        )

    @pytest.mark.parametrize("row_count", [10, 0])
    def test_the_first_publish_adopts_the_self_managed_table_the_schema_names(self, team: Team, row_count: int) -> None:
        schema, job = self._schema_and_job(team)
        table = self._self_managed_table(team, schema)
        credential_seen_by_introspection: list[object] = []

        def get_columns(table_self: DataWarehouseTable, safe_expose_ch_error: bool = True) -> dict:
            credential_seen_by_introspection.append(table_self.credential_id)
            return {"Order ID": {"clickhouse": "Nullable(Int64)", "hogql": "IntegerDatabaseField"}}

        with (
            patch.object(DataWarehouseTable, "get_columns", get_columns),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            self._publish(team, schema, job, row_count=row_count)

        table.refresh_from_db()
        schema.refresh_from_db()
        assert DataWarehouseTable.objects.filter(team=team, deleted=False).count() == 1
        assert schema.table_id == table.id
        assert (table.name, table.external_data_source_id, table.credential_id) == ("Raw_Orders", job.pipeline_id, None)
        assert (table.format, table.queryable_folder, table.size_in_s3_mib) == (
            DataWarehouseTableFormat.DeltaS3Wrapper,
            "raw_orders__query_a",
            3.0,
        )
        names = resolve_table_and_folder_names(schema.name, schema.resolved_s3_folder_name)
        assert table.url_pattern == job.url_pattern_by_schema(names.folder_name)
        assert table.options == {"kept": 1}
        # The customer's key can't read PostHog's bucket, so introspection must see the adopted row.
        assert credential_seen_by_introspection == [None]
        job.refresh_from_db()
        assert job.storage_delta_mib == 3.0

    @pytest.mark.parametrize("rule_added", [False, True])
    def test_a_migration_source_adopts_the_table_only_while_its_access_rules_still_fit(
        self, team: Team, rule_added: bool
    ) -> None:
        schema, job = self._schema_and_job(team)
        ExternalDataSource.objects.filter(pk=job.pipeline_id).update(
            connection_metadata={MIGRATION_MARKER_KEY: {"group_key": "s3/us-east-1/exports"}}
        )
        job.refresh_from_db()
        table = self._self_managed_table(team, schema)
        if rule_added:
            # Added after the migration linked the table, so the source has no rule that matches it.
            create_access_control(
                team_id=team.pk, resource="warehouse_table", resource_id=str(table.id), access_level="none"
            )

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            if rule_added:
                with pytest.raises(AdoptionAccessError, match="The table still reads its own files"):
                    self._publish(team, schema, job)
            else:
                self._publish(team, schema, job)

        table.refresh_from_db()
        schema.refresh_from_db()
        if rule_added:
            assert (table.external_data_source_id, schema.table_id) == (None, None)
            assert table.credential_id is not None
        else:
            assert (table.external_data_source_id, schema.table_id) == (job.pipeline_id, table.id)

    @pytest.mark.parametrize(
        "change",
        [
            {"url_pattern": "https://exports.s3.us-east-1.amazonaws.com/other/*.csv"},
            {"format": DataWarehouseTableFormat.Parquet},
            {"deleted": True},
        ],
    )
    def test_a_self_managed_table_that_changed_is_not_replaced(self, team: Team, change: dict) -> None:
        schema, job = self._schema_and_job(team)
        table = self._self_managed_table(team, schema, **change)
        before = (table.url_pattern, table.format, table.credential_id, table.deleted)

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            self._publish(team, schema, job)

        table.refresh_from_db()
        schema.refresh_from_db()
        assert (table.url_pattern, table.format, table.credential_id, table.deleted) == before
        assert table.external_data_source_id is None
        assert schema.table is not None and schema.table_id != table.id
        assert schema.table.name == build_table_name(job.pipeline, "orders")

    def test_a_table_of_another_team_is_not_replaced(self, team: Team) -> None:
        schema, job = self._schema_and_job(team)
        other_team = Team.objects.create(organization=team.organization, name="Other team")
        table = self._self_managed_table(team, schema, team_id=other_team.pk)

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            self._publish(team, schema, job)

        table.refresh_from_db()
        schema.refresh_from_db()
        assert table.external_data_source_id is None
        assert schema.table_id is not None and schema.table_id != table.id

    def test_an_adopted_table_left_unlinked_is_linked_by_the_next_publish(self, team: Team) -> None:
        schema, job = self._schema_and_job(team)
        table = self._self_managed_table(team, schema)
        no_files_yet = ServerException("No files in log segment", code=742)

        with patch.object(DataWarehouseTable, "get_columns", side_effect=no_files_yet):
            self._publish(team, schema, job)
        schema.refresh_from_db()
        table.refresh_from_db()
        assert (schema.table_id, table.external_data_source_id) == (None, job.pipeline_id)

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            self._publish(team, schema, job)

        schema.refresh_from_db()
        assert schema.table_id == table.id
        assert DataWarehouseTable.objects.filter(team=team, deleted=False).count() == 1

    def test_an_adopted_table_left_unlinked_is_relinked_before_the_next_extraction(self, team: Team) -> None:
        schema, job = self._schema_and_job(team)
        table = self._self_managed_table(team, schema)
        no_files_yet = ServerException("No files in log segment", code=742)
        with patch.object(DataWarehouseTable, "get_columns", side_effect=no_files_yet):
            self._publish(team, schema, job)
        schema.refresh_from_db()
        assert schema.table_id is None

        relinked = relink_orphan_table(schema, job.pipeline, MagicMock())

        schema.refresh_from_db()
        assert relinked is not None and relinked.id == table.id
        assert schema.table_id == table.id

    def test_a_self_managed_table_not_adopted_yet_is_not_relinked(self, team: Team) -> None:
        schema, job = self._schema_and_job(team)
        self._self_managed_table(team, schema)

        assert relink_orphan_table(schema, job.pipeline, MagicMock()) is None

        schema.refresh_from_db()
        assert schema.table_id is None

    def test_a_synced_table_keeps_its_options(self, team: Team) -> None:
        schema, job = self._schema_and_job(team)
        table = self._linked_table(team, schema, job, queryable_folder="orders__query_a")
        DataWarehouseTable.objects.filter(id=table.id).update(options={"csv_allow_double_quotes": True})

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=10,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="orders__query_b",
            )

        table.refresh_from_db()
        assert table.options == {"csv_allow_double_quotes": True}

    def test_a_schema_linked_to_its_cdc_companion_gets_its_own_table(self, team: Team) -> None:
        schema, job = self._schema_and_job(team)
        companion = self._linked_table(
            team, schema, job, queryable_folder="orders_cdc__query_a", storage_name="orders_cdc"
        )

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=10,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="orders__query_a",
            )

        schema.refresh_from_db()
        companion.refresh_from_db()
        assert schema.table is not None
        assert (schema.table.name, schema.table.queryable_folder) == (
            build_table_name(job.pipeline, "orders"),
            "orders__query_a",
        )
        assert companion.queryable_folder == "orders_cdc__query_a"

    def test_a_schema_whose_own_table_has_the_companion_name_keeps_it(self, team: Team) -> None:
        schema, job = self._schema_and_job(team)
        schema.s3_folder_name = "orders_cdc"
        schema.save()
        own_table = self._linked_table(team, schema, job, queryable_folder="orders_cdc__query_a")

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=10,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="orders_cdc__query_b",
            )

        schema.refresh_from_db()
        assert schema.table_id == own_table.id
        assert DataWarehouseTable.objects.filter(team=team, deleted=False).count() == 1

    @pytest.mark.parametrize(
        ("recorded_active", "expect_restart"),
        [
            # The recorded active folder is the one the pointer is on: the history stays contiguous, so
            # the publish step may keep trusting that an unrecorded slot has not been read since it began.
            pytest.param("orders__query_a", False, id="recorded_move"),
            # The pointer is not where the record says: a move was lost (a crash between the pointer
            # write and the record). Trusting the old history would let a slot that was read moments
            # ago be rewritten, so the history restarts now.
            pytest.param("orders__query_c", True, id="unrecorded_move"),
        ],
    )
    @time_machine.travel("2026-01-02T12:00:00Z", tick=False)
    def test_records_the_pointer_move_and_restarts_the_history_after_a_gap(
        self, team, recorded_active: str, expect_restart: bool
    ):
        schema, job = self._schema_and_job(team)
        self._linked_table(team, schema, job, queryable_folder="orders__query_a")
        long_ago = datetime(2026, 1, 1, tzinfo=UTC)
        config: dict = {}
        advance_query_folder_pointer(
            config, previous_folder="orders__query_b", queryable_folder=recorded_active, job_id="old-job", now=long_ago
        )
        advance_query_folder_pointer(
            config, previous_folder=None, queryable_folder="orders_cdc__query_a", job_id="cdc-job", now=long_ago
        )
        schema.sync_type_config = config
        schema.save()
        before = datetime.now(UTC)

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=10,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="orders__query_b",
            )

        schema.refresh_from_db()
        history = QueryFolderPointerHistory.from_config(schema.sync_type_config, "orders__query")
        assert history is not None
        assert history.active == "orders__query_b"
        assert history.active_job_id == str(job.id)
        a_stopped = history.stopped_being_active("orders__query_a")
        assert a_stopped is not None and a_stopped >= before
        assert history.stopped_being_active("orders__query_b") is None
        assert history.history_since is not None
        assert (history.history_since >= before) is expect_restart
        companion = QueryFolderPointerHistory.from_config(schema.sync_type_config, "orders_cdc__query")
        assert companion is not None and companion.active == "orders_cdc__query_a"

    def _register(
        self,
        team,
        schema,
        job,
        *,
        queryable_folder: str,
        delta_schema_json: str,
        table_schema_dict: dict[str, str] | None = None,
    ) -> None:
        async_to_sync(validate_schema_and_update_table)(
            run_id=str(job.id),
            team_id=team.pk,
            schema_id=schema.id,
            row_count=10,
            table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
            queryable_folder=queryable_folder,
            table_schema_dict=table_schema_dict or {"id": "IntegerDatabaseField"},
            delta_schema_json=delta_schema_json,
        )

    @pytest.mark.parametrize(
        ("changes", "expect_introspection"),
        [
            pytest.param({}, False, id="same_inputs"),
            # The Delta log gained a column: the DESCRIBE result changes with it.
            pytest.param({"delta_schema_json": '{"fields": ["id", "email"]}'}, True, id="delta_schema_changed"),
            # The user deselected a column: the projection over the same introspection changes.
            pytest.param({"enabled_columns": ["id"]}, True, id="enabled_columns_changed"),
            # The loader typed a column differently (JSON detection): the merge changes.
            pytest.param({"table_schema_dict": {"id": "StringJSONDatabaseField"}}, True, id="table_schema_changed"),
        ],
    )
    def test_introspects_again_only_when_a_registration_input_changed(
        self, team, changes: dict, expect_introspection: bool
    ):
        # A DESCRIBE of the published files runs against ClickHouse on every sync although the
        # schema rarely changes. Skipping it must not go further than that: the pointer flip and the
        # row count are what make the new files queryable, and any input the columns depend on must
        # bring the introspection back, or a deselected column would stay in HogQL.
        schema, job = self._schema_and_job(team)
        table = self._linked_table(team, schema, job, queryable_folder="orders__query_a")
        delta_schema_json = '{"fields": ["id"]}'

        with (
            patch.object(
                DataWarehouseTable, "get_columns", return_value={"id": {"clickhouse": "Int64", "hogql": "x"}}
            ) as get_columns,
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            self._register(team, schema, job, queryable_folder="orders__query_a", delta_schema_json=delta_schema_json)
            assert get_columns.call_count == 1
            if "enabled_columns" in changes:
                ExternalDataSchema.objects.filter(id=schema.id).update(enabled_columns=changes["enabled_columns"])
            self._register(
                team,
                schema,
                job,
                queryable_folder="orders__query_b",
                delta_schema_json=changes.get("delta_schema_json", delta_schema_json),
                table_schema_dict=changes.get("table_schema_dict"),
            )

        assert get_columns.call_count == (2 if expect_introspection else 1)
        table.refresh_from_db()
        assert table.queryable_folder == "orders__query_b"
        assert table.row_count == 10
        assert table.columns is not None
        assert table.columns["id"]["clickhouse"] == "Int64"
        schema.refresh_from_db()
        assert schema.sync_type_config[REGISTERED_SCHEMA_FINGERPRINT_KEY]

    def test_records_the_introspected_column_order(self, team):
        schema, job = self._schema_and_job(team)
        table = self._linked_table(team, schema, job, queryable_folder="orders__query_a")
        introspected = {
            "customer_name": {"clickhouse": "String", "hogql": "x"},
            "id": {"clickhouse": "Int64", "hogql": "x"},
            "total": {"clickhouse": "Float64", "hogql": "x"},
        }

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value=introspected),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            self._register(team, schema, job, queryable_folder="orders__query_a", delta_schema_json="{}")

        table.refresh_from_db()
        assert table.column_order == ["customer_name", "id", "total"]
        assert [name for name, _ in table.hogql_definition().fields.items()][:3] == ["customer_name", "id", "total"]

    def test_a_failed_introspection_leaves_no_fingerprint_behind(self, team):
        # get_columns() can fail on a table with no committed files (tolerated, see above). The next
        # sync must introspect again rather than trust a fingerprint for columns that were never written.
        schema, job = self._schema_and_job(team)
        self._linked_table(team, schema, job, queryable_folder="orders__query_a")
        no_files_error = ServerException("No files in log segment (in snapshot).", code=742)

        with (
            patch(f"{_TABLE_MODULE}.sync_execute", side_effect=no_files_error),
            patch(f"{_TABLE_MODULE}.time.sleep"),
            patch.object(DataWarehouseTable, "get_count", return_value=0),
        ):
            self._register(team, schema, job, queryable_folder="orders__query_a", delta_schema_json="{}")

        schema.refresh_from_db()
        assert REGISTERED_SCHEMA_FINGERPRINT_KEY not in schema.sync_type_config

    def test_zero_row_sync_creates_no_table(self, team):
        # The publish step republishes the whole delta table every run, so files being queryable
        # says nothing about this run writing any. A table born here has no column types to take -
        # the run wrote no arrow batches - and registers empty, which reads as data loss.
        schema, job = self._schema_and_job(team)
        assert schema.table is None

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=0,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="s3://bucket/orders",
            )

        schema.refresh_from_db()
        assert schema.table is None
        assert not DataWarehouseTable.objects.filter(external_data_source=schema.source, deleted=False).exists()

    def test_relinks_a_table_an_earlier_run_left_unlinked(self, team):
        # An orphan must be adopted and repointed, not left unlinked and not duplicated.
        schema, job = self._schema_and_job(team)
        orphan = self._linked_table(team, schema, job, queryable_folder="s3://bucket/orders_v1")
        ExternalDataSchema.objects.filter(id=schema.id).update(table=None)

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=team.pk,
                schema_id=schema.id,
                row_count=0,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="s3://bucket/orders_v2",
            )

        schema.refresh_from_db()
        orphan.refresh_from_db()
        assert schema.table_id == orphan.id
        assert orphan.queryable_folder == "s3://bucket/orders_v2"
        assert DataWarehouseTable.objects.filter(external_data_source=schema.source, deleted=False).count() == 1

    def test_does_not_adopt_a_table_another_schema_owns(self, team):
        # A pinned folder makes "public.orders" resolve to the same table name as "orders", so a
        # lookup on name alone would hand one schema the table its sibling is already using.
        owner, job = self._schema_and_job(team)
        owned = self._linked_table(team, owner, job, queryable_folder="s3://bucket/orders_v1")
        sibling = ExternalDataSchema.objects.create(
            name="public.orders", team=team, source=owner.source, s3_folder_name="orders"
        )
        sibling_job = ExternalDataJob.objects.create(
            team=team, pipeline=owner.source, schema=sibling, status=ExternalDataJobStatus.RUNNING, rows_synced=10
        )

        with (
            patch.object(DataWarehouseTable, "get_columns", return_value={}),
            patch.object(DataWarehouseTable, "get_count", return_value=150),
        ):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(sibling_job.id),
                team_id=team.pk,
                schema_id=sibling.id,
                row_count=10,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="s3://bucket/orders_v2",
            )

        owner.refresh_from_db()
        sibling.refresh_from_db()
        owned.refresh_from_db()
        assert owner.table_id == owned.id
        assert sibling.table_id not in (None, owned.id)
        assert owned.queryable_folder == "s3://bucket/orders_v1"


class TestUpdateLastSyncedAt:
    @pytest.mark.asyncio
    async def test_retries_transient_query_wait_timeout_then_succeeds(self):
        # A saturated pgbouncer pool can reject either read with `query_wait_timeout` before the
        # query ever reaches Postgres, so retrying the whole lookup+save is safe and avoids
        # failing the whole import activity over a momentary blip.
        job = MagicMock()
        get_job = MagicMock(side_effect=[OperationalError("query_wait_timeout"), job])
        update_keys = MagicMock()

        with (
            patch(f"{_PIPELINE_SYNC_MODULE}.ExternalDataJob.objects.get", get_job),
            patch(f"{_PIPELINE_SYNC_MODULE}.update_sync_type_config_keys", update_keys),
            patch(f"{_DB_RETRY_MODULE}.close_old_connections") as close,
            patch(f"{_DB_RETRY_MODULE}.time.sleep") as sleep,
        ):
            await update_last_synced_at(job_id="job-1", schema_id="schema-1", team_id=1)

        assert get_job.call_count == 2
        update_keys.assert_called_once()
        assert update_keys.call_args.kwargs["extra_model_fields"] == {
            "last_synced_at": job.created_at,
            "last_checked_at": job.created_at,
        }
        close.assert_called_once()
        sleep.assert_called_once_with(2)

    @pytest.mark.asyncio
    async def test_stamps_the_full_run_marker(self):
        # `_fast_return_eligible` reads this to force one extracting run per interval, so a run
        # that reaches post-load must leave it behind.
        update_keys = MagicMock()

        with (
            patch(f"{_PIPELINE_SYNC_MODULE}.ExternalDataJob.objects.get", MagicMock(return_value=MagicMock())),
            patch(f"{_PIPELINE_SYNC_MODULE}.update_sync_type_config_keys", update_keys),
        ):
            await update_last_synced_at(job_id="job-1", schema_id="schema-1", team_id=1)

        assert "last_full_run_at" in update_keys.call_args.kwargs["updates"]


class TestSetInitialSyncComplete(BaseTest):
    """The purge-then-flip contract: a CDC snapshot schema's buffer prefix is purged before the
    streaming flip (stale pre-snapshot files merged after the flip resurrect rows the snapshot
    wiped), and NEVER purged when the schema is already streaming (those files are live,
    unconsumed changes)."""

    def _schema(
        self, *, sync_type: str, config: dict, initial_sync_complete: bool, job_inputs: dict | None = None
    ) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Postgres",
            job_inputs=job_inputs or {},
        )
        return ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source=source,
            name="public.users",
            sync_type=sync_type,
            sync_type_config=config,
            initial_sync_complete=initial_sync_complete,
        )

    @parameterized.expand(
        [
            # The flip: stale buffer must be gone before streaming resumes.
            ("cdc_snapshot_first_completion", "cdc", {"cdc_mode": "snapshot"}, False, True, "streaming"),
            # Already streaming (idempotent completion call): purging would delete live files.
            ("cdc_already_streaming", "cdc", {"cdc_mode": "streaming"}, True, False, "streaming"),
            # Non-CDC schemas have no buffer; purge must not run.
            ("non_cdc", "full_refresh", {}, False, False, None),
        ]
    )
    def test_purges_buffer_only_on_snapshot_to_streaming_flip(
        self,
        _name: str,
        sync_type: str,
        config: dict,
        initial_flag: bool,
        expects_purge: bool,
        expected_cdc_mode: str | None,
    ) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
            _purge_stale_buffer_then_mark_initial_sync_complete,
        )

        schema = self._schema(sync_type=sync_type, config=config, initial_sync_complete=initial_flag)
        calls: list[str] = []

        def _record_purge(team_id: int, schema_id: str, logger, *, strict: bool = False) -> None:
            assert strict, "flip purge must be strict — a swallowed failure re-ships the phantom-row bug"
            fresh = ExternalDataSchema.objects.get(id=schema_id)
            assert not fresh.initial_sync_complete, "purge must run BEFORE the flip commits"
            calls.append(schema_id)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.purge_buffer_prefix",
            side_effect=_record_purge,
        ):
            _purge_stale_buffer_then_mark_initial_sync_complete(str(schema.id), self.team.pk, MagicMock())

        schema.refresh_from_db()
        assert schema.initial_sync_complete is True
        assert (calls == [str(schema.id)]) is expects_purge
        assert schema.sync_type_config.get("cdc_mode") == expected_cdc_mode

    def test_a_snapshot_the_buffer_carried_keeps_its_files_and_the_flip_clears_the_marker(self) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
            _purge_stale_buffer_then_mark_initial_sync_complete,
        )

        schema = self._schema(
            sync_type="cdc",
            config={"cdc_mode": "snapshot", "cdc_snapshot_lane": "buffer"},
            initial_sync_complete=False,
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.purge_buffer_prefix"
        ) as purge:
            _purge_stale_buffer_then_mark_initial_sync_complete(str(schema.id), self.team.pk, MagicMock())

        purge.assert_not_called()
        schema.refresh_from_db()
        assert schema.initial_sync_complete is True
        assert schema.sync_type_config.get("cdc_mode") == "streaming"
        assert "cdc_snapshot_lane" not in schema.sync_type_config


class TestSnapshotHandoverHoldsTheRowLock(NonAtomicBaseTest):
    def test_capture_cannot_mark_the_table_while_the_hand_over_purges(self) -> None:
        # Capture marks the table under this row lock before it writes. Were the lock released
        # between the hand-over's marker read and its purge, capture could mark the table and write a
        # file that the purge then deletes.
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
            _purge_stale_buffer_then_mark_initial_sync_complete,
        )

        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Postgres",
        )
        schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source=source,
            name="public.users",
            sync_type="cdc",
            sync_type_config={"cdc_mode": "snapshot"},
            initial_sync_complete=False,
        )
        row_free_during_purge: list[bool] = []

        def _lock_from_another_connection(*_args, **_kwargs) -> None:
            other = connections.create_connection("default")
            try:
                with other.cursor() as cursor:
                    cursor.execute(
                        "SELECT 1 FROM posthog_externaldataschema WHERE id = %s FOR UPDATE NOWAIT", [str(schema.id)]
                    )
                    row_free_during_purge.append(cursor.fetchone() is not None)
            except OperationalError:
                row_free_during_purge.append(False)
            finally:
                other.close()

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.purge_buffer_prefix",
            side_effect=_lock_from_another_connection,
        ):
            _purge_stale_buffer_then_mark_initial_sync_complete(str(schema.id), self.team.pk, MagicMock())

        assert row_free_during_purge == [False]
        schema.refresh_from_db()
        assert schema.sync_type_config["cdc_mode"] == "streaming"

    def test_inflight_sync_re_reads_enabled_columns_before_persisting(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Stripe",
        )
        table = DataWarehouseTable.objects.create(
            name="stripe_customer",
            format=DataWarehouseTableFormat.DeltaS3Wrapper,
            team=self.team,
            url_pattern="https://bucket.s3/customer/*",
            queryable_folder="customer__query_1",
            row_count=5,
            external_data_source=source,
            columns={"id": {"clickhouse": "String"}, "email": {"clickhouse": "Nullable(String)"}},
        )
        schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source=source,
            name="Customer",
            table=table,
            should_sync=True,
            enabled_columns=None,
            sync_type="full_refresh",
        )
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJobStatus.RUNNING,
            workflow_id="wf-inflight-enabled",
        )

        # Simulate a concurrent column deselection landing while get_columns() is in flight.
        def _get_columns_while_deselecting(*_args, **_kwargs) -> dict[str, dict[str, object]]:
            ExternalDataSchema.objects.filter(id=schema.id).update(enabled_columns=["id"])
            return {
                "id": {"clickhouse": "String", "hogql": "StringDatabaseField", "valid": True},
                "email": {"clickhouse": "Nullable(String)", "hogql": "StringDatabaseField", "valid": True},
            }

        with patch.object(DataWarehouseTable, "get_columns", side_effect=_get_columns_while_deselecting):
            async_to_sync(validate_schema_and_update_table)(
                run_id=str(job.id),
                team_id=self.team.pk,
                schema_id=schema.id,
                row_count=5,
                table_format=DataWarehouseTableFormat.DeltaS3Wrapper,
                queryable_folder="customer__query_2",
                table_schema_dict={"id": "String", "email": "Nullable(String)"},
                primary_keys=["id"],
            )

        table.refresh_from_db()
        assert list((table.columns or {}).keys()) == ["id"]
