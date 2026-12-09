import re
import uuid
import socket
from contextlib import nullcontext

import pytest
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

import psycopg
import psycopg.errors
from parameterized import parameterized
from sshtunnel import BaseSSHTunnelForwarderError

from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import add_table_failure_message
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import (
    CDCTarget,
    read_active_cdc_tables,
    read_cdc_settings,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.types import CDCLag
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import HostNotAllowedError
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import (
    ManagedPublicationMissingError,
    PostgresCDCAdapter,
    _slot_setup_error_message,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.client_deadline import (
    ClientDeadlineExceededError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import SSLRequiredError
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

_ADAPTER = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter"
_POSTGRES = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"
_CLIENT_DEADLINE = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.client_deadline"


def _target(**cdc_overrides) -> CDCTarget:
    return CDCTarget(
        source_id="019ef4e8-3bfd-0000-63c8-31abf0d57db8",
        source_type="Postgres",
        team_id=1,
        config=PostgresSource().parse_config(
            {
                "host": "localhost",
                "port": 5432,
                "database": "app",
                "user": "user",
                "password": "pass",
                "schema": "public",
            }
        ),
        require_ssl=False,
        cdc_settings=cdc_overrides,
    )


def _fake_conn():
    cm = MagicMock()
    cm.return_value.__enter__.return_value = object()
    cm.return_value.__exit__.return_value = None
    return cm


class TestSetupResourcesPreflight:
    @patch(f"{_ADAPTER}.drop_slot_and_publication")
    @patch(f"{_ADAPTER}.create_publication")
    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.publication_exists", return_value=False)
    @patch(f"{_ADAPTER}.slot_exists", return_value=True)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_posthog_refuses_when_slot_already_exists(
        self, _conn, _slot_exists, _pub_exists, mock_create_slot, mock_create_publication, mock_drop
    ) -> None:
        fields, error = PostgresCDCAdapter().setup_resources(
            _target(), {"cdc_management_mode": "posthog", "cdc_slot_name": "existing_slot"}
        )
        assert fields == {}
        assert error is not None and "already exists" in error
        # Must not create, and must not roll back (drop) a slot it didn't create.
        mock_create_slot.assert_not_called()
        mock_create_publication.assert_not_called()
        mock_drop.assert_not_called()

    @patch(f"{_ADAPTER}.drop_slot_and_publication")
    @patch(f"{_ADAPTER}.create_publication")
    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.publication_exists", return_value=True)
    @patch(f"{_ADAPTER}.slot_exists", return_value=False)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_posthog_refuses_when_publication_already_exists(
        self, _conn, _slot_exists, _pub_exists, mock_create_slot, mock_create_publication, mock_drop
    ) -> None:
        fields, error = PostgresCDCAdapter().setup_resources(
            _target(), {"cdc_management_mode": "posthog", "cdc_publication_name": "existing_pub"}
        )
        assert fields == {}
        assert error is not None and "already exists" in error
        mock_create_slot.assert_not_called()
        mock_create_publication.assert_not_called()
        mock_drop.assert_not_called()

    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.create_publication")
    @patch(f"{_ADAPTER}.publication_exists", return_value=True)
    @patch(f"{_ADAPTER}.slot_exists", return_value=True)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_posthog_adopts_existing_default_slot_and_publication(
        self, _conn, _slot_exists, _pub_exists, mock_create_publication, mock_create_slot
    ) -> None:
        source = _target()
        fields, error = PostgresCDCAdapter().setup_resources(source, {"cdc_management_mode": "posthog"})

        assert error is None
        assert fields == {
            "cdc_management_mode": "posthog",
            "cdc_slot_name": "posthog_019ef4e83bfd",
            "cdc_publication_name": "posthog_pub_019ef4e83bfd",
        }
        mock_create_slot.assert_not_called()
        mock_create_publication.assert_not_called()

    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.create_publication")
    @patch(f"{_ADAPTER}.publication_exists", return_value=False)
    @patch(f"{_ADAPTER}.slot_exists", return_value=True)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_posthog_recreates_missing_default_publication_when_adopting_slot(
        self, _conn, _slot_exists, _pub_exists, mock_create_publication, mock_create_slot
    ) -> None:
        source = _target()
        fields, error = PostgresCDCAdapter().setup_resources(source, {"cdc_management_mode": "posthog"})

        assert error is None
        assert fields["cdc_slot_name"] == "posthog_019ef4e83bfd"
        assert fields["cdc_publication_name"] == "posthog_pub_019ef4e83bfd"
        mock_create_publication.assert_called_once()
        assert mock_create_publication.call_args.args[1] == "posthog_pub_019ef4e83bfd"
        mock_create_slot.assert_not_called()

    @patch(f"{_ADAPTER}.create_slot", return_value="0/AA")
    @patch(f"{_ADAPTER}.create_publication")
    @patch(f"{_ADAPTER}.publication_exists", return_value=True)
    @patch(f"{_ADAPTER}.slot_exists", return_value=False)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_posthog_adopts_existing_default_publication_and_creates_missing_slot(
        self, _conn, _slot_exists, _pub_exists, mock_create_publication, mock_create_slot
    ) -> None:
        source = _target()
        fields, error = PostgresCDCAdapter().setup_resources(source, {"cdc_management_mode": "posthog"})

        assert error is None
        assert fields["cdc_slot_name"] == "posthog_019ef4e83bfd"
        assert fields["cdc_publication_name"] == "posthog_pub_019ef4e83bfd"
        assert fields["cdc_consistent_point"] == "0/AA"
        mock_create_slot.assert_called_once()
        assert mock_create_slot.call_args.args[1] == "posthog_019ef4e83bfd"
        mock_create_publication.assert_not_called()

    @patch(f"{_ADAPTER}.drop_slot")
    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.publication_exists", return_value=True)
    @patch(f"{_ADAPTER}.slot_exists", return_value=True)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_self_managed_refuses_when_slot_already_exists(
        self, _conn, _slot_exists, _pub_exists, mock_create, mock_drop
    ) -> None:
        fields, error = PostgresCDCAdapter().setup_resources(
            _target(), {"cdc_management_mode": "self_managed", "cdc_slot_name": "existing_slot"}
        )
        assert fields == {}
        assert error is not None and "already exists" in error
        mock_create.assert_not_called()
        mock_drop.assert_not_called()

    @patch(f"{_ADAPTER}.drop_publication")
    @patch(f"{_ADAPTER}.drop_slot")
    @patch(f"{_ADAPTER}.create_slot", side_effect=RuntimeError("boom"))
    @patch(f"{_ADAPTER}.create_publication")
    @patch(f"{_ADAPTER}.publication_exists", return_value=False)
    @patch(f"{_ADAPTER}.slot_exists", return_value=False)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_posthog_rolls_back_only_after_verifying_absence(
        self, _conn, _slot_exists, _pub_exists, mock_create_publication, _create_slot, mock_drop_slot, mock_drop_pub
    ) -> None:
        # Publication was created before slot creation failed → only the publication is rolled back.
        fields, error = PostgresCDCAdapter().setup_resources(
            _target(),
            {"cdc_management_mode": "posthog", "cdc_slot_name": "s", "cdc_publication_name": "p"},
        )
        assert fields == {}
        assert error is not None and "boom" in error
        mock_create_publication.assert_called_once()
        mock_drop_slot.assert_not_called()
        mock_drop_pub.assert_called_once()
        assert mock_drop_pub.call_args.args[1] == "p"


class TestSlotSetupErrorMessage:
    def test_permission_error_suggests_incremental_sync(self) -> None:
        error = _slot_setup_error_message(
            psycopg.errors.InsufficientPrivilege("permission denied to create replication slot")
        )
        assert "Incremental sync" in error
        assert "permission denied to create replication slot" in error

    def test_must_be_superuser_message_suggests_incremental_sync(self) -> None:
        error = _slot_setup_error_message(Exception("ERROR: must be superuser or replication role"))
        assert "Incremental sync" in error

    def test_table_ownership_error_points_at_ownership_not_replication(self) -> None:
        # A role with REPLICATION and SELECT but no ownership gets this from CREATE PUBLICATION.
        # The generic permission message asks for replication access, which does not fix it.
        error = _slot_setup_error_message(psycopg.errors.InsufficientPrivilege("must be owner of table orders"))
        assert "must be owner of table orders" in error
        assert "owner" in error
        assert "replication" not in error.lower()
        assert "Incremental sync" in error

    def test_read_only_transaction_error_points_at_primary(self) -> None:
        error = _slot_setup_error_message(Exception("cannot execute CREATE PUBLICATION in a read-only transaction"))
        assert "primary database" in error
        assert "Incremental sync" in error

    def test_non_permission_error_keeps_raw_message_only(self) -> None:
        error = _slot_setup_error_message(RuntimeError("connection reset"))
        assert error == "Failed to create replication slot: connection reset"

    def test_undefined_table_points_at_renamed_or_dropped_table(self) -> None:
        # ALTER PUBLICATION ADD TABLE raises this when the table no longer exists on the
        # source database, e.g. it was renamed or dropped after PostHog last synced the schema.
        error = _slot_setup_error_message(psycopg.errors.UndefinedTable('relation "public.orders" does not exist'))
        assert 'relation "public.orders" does not exist' in error
        assert "doesn't exist on your database" in error

    def test_undefined_publication_points_at_repair_cdc(self) -> None:
        # ALTER PUBLICATION ADD TABLE raises this when the publication itself was dropped on the
        # source database. Without this branch the raw driver text falls through to the generic
        # "Failed to create replication slot" message and gets reported as a platform error.
        error = _slot_setup_error_message(
            psycopg.errors.UndefinedObject('publication "posthog_pub_abc123" does not exist')
        )
        assert 'publication "posthog_pub_abc123" does not exist' in error
        assert "Repair CDC" in error


class TestRecreateStream:
    @patch(f"{_ADAPTER}.create_slot_and_publication")
    @patch(f"{_ADAPTER}.create_slot", return_value="0/AA")
    @patch(f"{_ADAPTER}.publication_exists", return_value=True)
    @patch(f"{_ADAPTER}.drop_slot")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_drops_and_recreates_slot_against_existing_publication(
        self, _conn, mock_drop, _pub_exists, mock_create, mock_create_slot_and_pub
    ) -> None:
        source = _target(
            cdc_enabled=True,
            cdc_management_mode="posthog",
            cdc_slot_name="posthog_slot",
            cdc_publication_name="posthog_pub",
        )

        fields = PostgresCDCAdapter().recreate_stream(source, tables=["users", "orders"])

        assert fields == {"cdc_consistent_point": "0/AA"}
        mock_drop.assert_called_once()
        assert mock_drop.call_args.args[1] == "posthog_slot"
        mock_create.assert_called_once()
        assert mock_create.call_args.args[1] == "posthog_slot"
        mock_create_slot_and_pub.assert_not_called()

    @pytest.mark.parametrize(
        "tables,expected_pairs",
        [
            # Bare names fall back to the source's default schema.
            (["users"], [("public", "users")]),
            # A schema-qualified name keeps its own schema; a bare name still uses the default.
            # Regression: previously every table was forced under the source default schema,
            # so `tll.students` became `public."tll.students"` and CREATE PUBLICATION failed.
            (["tll.students", "orders"], [("tll", "students"), ("public", "orders")]),
        ],
    )
    @patch(f"{_ADAPTER}.create_slot_and_publication", return_value="0/BB")
    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.publication_exists", return_value=False)
    @patch(f"{_ADAPTER}.drop_slot")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_recreates_publication_qualifying_each_table_by_its_own_schema(
        self, _conn, mock_drop, _pub_exists, mock_create, mock_create_slot_and_pub, tables, expected_pairs
    ) -> None:
        source = _target(
            cdc_enabled=True,
            cdc_management_mode="posthog",
            cdc_slot_name="posthog_slot",
            cdc_publication_name="posthog_pub",
        )

        fields = PostgresCDCAdapter().recreate_stream(source, tables=tables)

        assert fields == {"cdc_consistent_point": "0/BB"}
        mock_create_slot_and_pub.assert_called_once()
        assert mock_create_slot_and_pub.call_args.args[1:3] == ("posthog_slot", "posthog_pub")
        assert mock_create_slot_and_pub.call_args.kwargs["tables"] == expected_pairs
        mock_create.assert_not_called()

    @patch(f"{_ADAPTER}.create_slot_and_publication")
    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.publication_exists", return_value=False)
    @patch(f"{_ADAPTER}.drop_slot")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_raises_when_self_managed_publication_missing(
        self, _conn, mock_drop, _pub_exists, mock_create, mock_create_slot_and_pub
    ) -> None:
        source = _target(
            cdc_enabled=True,
            cdc_management_mode="self_managed",
            cdc_slot_name="posthog_slot",
            cdc_publication_name="customer_pub",
        )

        with pytest.raises(RuntimeError, match="does not exist"):
            PostgresCDCAdapter().recreate_stream(source, tables=["users"])

        mock_create.assert_not_called()
        mock_create_slot_and_pub.assert_not_called()

    def test_raises_without_slot_name(self) -> None:
        source = _target(cdc_enabled=True)
        with pytest.raises(RuntimeError, match="no slot name"):
            PostgresCDCAdapter().recreate_stream(source, tables=[])

    @patch(f"{_POSTGRES}.time.sleep")
    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.publication_exists", return_value=True)
    @patch(f"{_ADAPTER}.drop_slot")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_retries_recreation_after_transient_connection_drop(
        self, _conn, mock_drop, _pub_exists, mock_create_slot, _sleep
    ) -> None:
        # The source terminates our backend mid-recreate (deploy/failover); recovery must reconnect
        # and retry rather than fail the whole run. drop-before-create keeps the retry idempotent.
        mock_create_slot.side_effect = [
            psycopg.errors.AdminShutdown("terminating connection due to administrator command"),
            "0/CC",
        ]
        source = _target(
            cdc_enabled=True,
            cdc_management_mode="posthog",
            cdc_slot_name="posthog_slot",
            cdc_publication_name="posthog_pub",
        )

        fields = PostgresCDCAdapter().recreate_stream(source, tables=["users"])

        assert fields == {"cdc_consistent_point": "0/CC"}
        assert mock_create_slot.call_count == 2
        assert mock_drop.call_count == 2

    @patch(f"{_POSTGRES}.time.sleep")
    @patch(f"{_ADAPTER}.create_slot")
    @patch(f"{_ADAPTER}.publication_exists", return_value=True)
    @patch(f"{_ADAPTER}.drop_slot")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_retries_recreation_after_transient_connect_timeout(
        self, _conn, mock_drop, _pub_exists, mock_create_slot, _sleep
    ) -> None:
        # classify_postgres_cdc_error now treats ConnectionTimeout as non-retryable, on the
        # assumption every in-process reconnect already timed out (mirroring the main streaming
        # path's _connect_with_dropped_retry). Recreation must retry a connect timeout the same
        # way it retries a mid-stream drop, or a single transient timeout here would abort
        # recovery instead of reaching that exhausted state.
        mock_create_slot.side_effect = [
            psycopg.errors.ConnectionTimeout("connection timeout expired"),
            "0/DD",
        ]
        source = _target(
            cdc_enabled=True,
            cdc_management_mode="posthog",
            cdc_slot_name="posthog_slot",
            cdc_publication_name="posthog_pub",
        )

        fields = PostgresCDCAdapter().recreate_stream(source, tables=["users"])

        assert fields == {"cdc_consistent_point": "0/DD"}
        assert mock_create_slot.call_count == 2
        assert mock_drop.call_count == 2


class TestAlterPublicationMembership:
    @patch(f"{_ADAPTER}.add_table_to_publication")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_add_table_noop_for_self_managed(self, _conn, mock_add) -> None:
        source = _target(cdc_enabled=True, cdc_management_mode="self_managed", cdc_publication_name="pub")
        PostgresCDCAdapter().add_table(source, "public", "orders", [])
        mock_add.assert_not_called()

    @patch(f"{_ADAPTER}.add_table_to_publication")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_add_table_for_posthog_managed(self, _conn, mock_add) -> None:
        source = _target(cdc_enabled=True, cdc_management_mode="posthog", cdc_publication_name="pub")
        PostgresCDCAdapter().add_table(source, "public", "orders", [])
        mock_add.assert_called_once()
        assert mock_add.call_args.args[1:] == ("pub", "public", "orders")

    @patch(f"{_ADAPTER}.remove_table_from_publication")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_remove_table_for_posthog_managed(self, _conn, mock_remove) -> None:
        source = _target(cdc_enabled=True, cdc_management_mode="posthog", cdc_publication_name="pub")
        PostgresCDCAdapter().remove_table(source, "analytics", "events")
        mock_remove.assert_called_once()
        assert mock_remove.call_args.args[1:] == ("pub", "analytics", "events")

    @patch(f"{_ADAPTER}.add_table_to_publication")
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_add_table_noop_without_publication(self, _conn, mock_add) -> None:
        source = _target(cdc_enabled=True, cdc_management_mode="posthog")
        PostgresCDCAdapter().add_table(source, "public", "orders", [])
        mock_add.assert_not_called()

    @patch(f"{_ADAPTER}.add_table_to_publication", side_effect=psycopg.errors.InsufficientPrivilege("must be owner"))
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_add_table_raises_when_the_publication_rejects_the_table(self, _conn, _mock_add) -> None:
        source = _target(cdc_enabled=True, cdc_management_mode="posthog", cdc_publication_name="pub")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            PostgresCDCAdapter().add_table(source, "public", "orders", [])

    @patch(f"{_ADAPTER}.remove_table_from_publication", side_effect=psycopg.OperationalError("connection refused"))
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_remove_table_stays_best_effort(self, _conn, mock_remove) -> None:
        source = _target(cdc_enabled=True, cdc_management_mode="posthog", cdc_publication_name="pub")
        PostgresCDCAdapter().remove_table(source, "public", "orders")
        mock_remove.assert_called_once()


class _PublicationCatalog:
    """Answers the publication statements of slot_manager the way Postgres does, so a test
    can assert which publications and members the source database ends with."""

    def __init__(self, publications: dict[str, set[str]]) -> None:
        self.publications = publications
        self._row: tuple | None = None

    def cursor(self) -> "_PublicationCatalog":
        return self

    def __enter__(self) -> "_PublicationCatalog":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def fetchone(self) -> tuple | None:
        return self._row

    def execute(self, query) -> None:
        statement = query.as_string(None)
        if match := re.fullmatch(r"SELECT 1 FROM pg_publication WHERE pubname = '(\w+)'", statement):
            self._row = (1,) if match.group(1) in self.publications else None
        elif match := re.fullmatch(r'CREATE PUBLICATION "(\w+)"', statement):
            if match.group(1) in self.publications:
                raise psycopg.errors.DuplicateObject(f'publication "{match.group(1)}" already exists')
            self.publications[match.group(1)] = set()
        elif match := re.fullmatch(r'ALTER PUBLICATION "(\w+)" ADD TABLE "(\w+)"\."(\w+)"', statement):
            name, table = match.group(1), f"{match.group(2)}.{match.group(3)}"
            if name not in self.publications:
                raise psycopg.errors.UndefinedObject(f'publication "{name}" does not exist')
            if table in self.publications[name]:
                raise psycopg.errors.DuplicateObject(f'relation "{match.group(3)}" is already member')
            self.publications[name].add(table)
        else:
            raise AssertionError(f"The publication catalog does not answer this statement: {statement}")


class TestAddTableWhenManagedPublicationIsMissing(BaseTest):
    def _source(self) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team=self.team,
            source_type="Postgres",
            job_inputs={
                "schema": "public",
                "cdc_enabled": True,
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "posthog_slot",
                "cdc_publication_name": "posthog_pub",
            },
        )

    def _schema(self, source: ExternalDataSource, name: str, **fields) -> None:
        ExternalDataSchema.objects.create(team=self.team, source=source, name=name, **fields)

    def _add_orders(self, source: ExternalDataSource, catalog: _PublicationCatalog) -> None:
        with patch(f"{_ADAPTER}.cdc_target_connection", side_effect=lambda *_, **__: nullcontext(catalog)):
            PostgresCDCAdapter().add_table(
                _target(**read_cdc_settings(source)),
                "public",
                "orders",
                read_active_cdc_tables(source.team_id, source.id, "public"),
            )

    @parameterized.expand(
        [
            ("no_other_schemas", []),
            ("the_enabled_table_itself", [("orders", {"should_sync": True, "sync_type": "cdc"})]),
            ("other_cdc_table_with_sync_off", [("users", {"should_sync": False, "sync_type": "cdc"})]),
            ("other_deleted_cdc_table", [("users", {"should_sync": True, "sync_type": "cdc", "deleted": True})]),
            ("other_incremental_table", [("users", {"should_sync": True, "sync_type": "incremental"})]),
        ]
    )
    def test_recreates_the_publication_when_no_other_table_streams(self, _name, schemas) -> None:
        source = self._source()
        for name, fields in schemas:
            self._schema(source, name, **fields)
        catalog = _PublicationCatalog({})

        self._add_orders(source, catalog)

        assert catalog.publications == {"posthog_pub": {"public.orders"}}

    def test_points_to_repair_when_another_table_streams_through_the_publication(self) -> None:
        source = self._source()
        self._schema(source, "users", should_sync=True, sync_type="cdc")
        catalog = _PublicationCatalog({})

        with pytest.raises(ManagedPublicationMissingError) as exc_info:
            self._add_orders(source, catalog)
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.cdc.adapters.capture_exception"
        ) as mock_capture:
            message = add_table_failure_message(PostgresCDCAdapter(), exc_info.value, source, "public", "orders")

        assert catalog.publications == {}
        assert "Repair CDC" in message
        mock_capture.assert_not_called()

    def test_adds_the_table_when_the_publication_exists(self) -> None:
        source = self._source()
        self._schema(source, "users", should_sync=True, sync_type="cdc")
        catalog = _PublicationCatalog({"posthog_pub": {"public.users"}})

        self._add_orders(source, catalog)

        assert catalog.publications == {"posthog_pub": {"public.users", "public.orders"}}


class TestGetStatus:
    @patch(f"{_ADAPTER}.get_publication_tables", return_value=["public.orders", "public.users"])
    @patch(f"{_ADAPTER}.get_slot_lag_bytes", return_value=42)
    @patch(f"{_ADAPTER}.publication_exists", return_value=True)
    @patch(f"{_ADAPTER}.slot_exists", return_value=True)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_includes_published_tables(self, _conn, _slot, _pub, _lag, mock_tables) -> None:
        source = _target(cdc_enabled=True, cdc_slot_name="slot", cdc_publication_name="pub")
        status = PostgresCDCAdapter().get_status(source)
        assert status == {
            "slot_name": "slot",
            "publication_name": "pub",
            "slot_exists": True,
            "publication_exists": True,
            "lag_bytes": 42,
            "published_tables": ["public.orders", "public.users"],
        }
        mock_tables.assert_called_once()
        assert mock_tables.call_args.args[1] == "pub"

    @patch(f"{_ADAPTER}.get_publication_tables")
    @patch(f"{_ADAPTER}.get_slot_lag_bytes", return_value=None)
    @patch(f"{_ADAPTER}.publication_exists", return_value=False)
    @patch(f"{_ADAPTER}.slot_exists", return_value=False)
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_skips_table_lookup_when_publication_missing(self, _conn, _slot, _pub, _lag, mock_tables) -> None:
        source = _target(cdc_enabled=True, cdc_slot_name="slot", cdc_publication_name="pub")
        status = PostgresCDCAdapter().get_status(source)
        assert status["published_tables"] == []
        mock_tables.assert_not_called()


class TestGetLag:
    @parameterized.expand([("slot_reports_a_position", 4096, 2048), ("slot_missing", None, None)])
    @patch(f"{_ADAPTER}.get_max_slot_wal_keep_size_mb")
    @patch(f"{_ADAPTER}.get_slot_lag_bytes")
    def test_reads_the_lag_and_the_retention_cap_of_the_stored_slot(
        self, _name, lag_bytes, cap_mb, mock_lag, mock_cap
    ) -> None:
        mock_lag.return_value = lag_bytes
        mock_cap.return_value = cap_mb
        conn = object()

        lag = PostgresCDCAdapter().get_lag(conn, _target(cdc_enabled=True, cdc_slot_name="slot"))

        mock_lag.assert_called_once_with(conn, "slot")
        assert lag == (None if lag_bytes is None else CDCLag(behind_bytes=lag_bytes, retention_cap_mb=cap_mb))

    @patch(f"{_ADAPTER}.get_max_slot_wal_keep_size_mb", return_value=None)
    def test_a_lag_query_the_server_never_answers_ends_at_the_deadline(self, _cap) -> None:
        client_end, server_end = socket.socketpair()
        client_end.settimeout(5)
        conn = MagicMock()
        conn.fileno.return_value = client_end.fileno()

        def stalled_query(_conn, _slot):
            # Returns only once the deadline shuts the socket down, as a blocked libpq read does.
            client_end.recv(1)
            raise psycopg.OperationalError("server closed the connection unexpectedly")

        try:
            with (
                patch(f"{_ADAPTER}.LAG_CHECK_CLIENT_DEADLINE_SECONDS", 0.01),
                patch(f"{_CLIENT_DEADLINE}.CANCEL_GRACE_SECONDS", 0.01),
                patch(f"{_ADAPTER}.get_slot_lag_bytes", side_effect=stalled_query),
                pytest.raises(ClientDeadlineExceededError),
            ):
                PostgresCDCAdapter().get_lag(conn, _target(cdc_enabled=True, cdc_slot_name="slot"))
        finally:
            client_end.close()
            server_end.close()


class TestValidatePrerequisites:
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.prerequisite_validator.validate_cdc_prerequisites",
        return_value=[],
    )
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_reads_the_slot_and_publication_from_the_setup_fields(self, _conn, mock_validate) -> None:
        PostgresCDCAdapter().validate_prerequisites(
            _target(),
            management_mode="self_managed",
            tables=[],
            schema="public",
            setup={"cdc_slot_name": "", "cdc_publication_name": "customer_pub"},
        )

        assert mock_validate.call_args.kwargs["slot_name"] is None
        assert mock_validate.call_args.kwargs["publication_name"] == "customer_pub"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.prerequisite_validator.validate_cdc_prerequisites",
        return_value=[],
    )
    @patch(f"{_ADAPTER}.cdc_target_connection", new_callable=_fake_conn)
    def test_resolves_the_default_publication_for_posthog_managed_mode(self, _conn, mock_validate) -> None:
        source = _target()

        PostgresCDCAdapter().validate_prerequisites(
            source,
            management_mode="posthog",
            tables=[],
            schema="public",
            setup={"cdc_slot_name": "", "cdc_publication_name": None},
        )

        assert (
            mock_validate.call_args.kwargs["publication_name"] == f"posthog_pub_{uuid.UUID(source.source_id).hex[:12]}"
        )


class TestIsConnectionError:
    # A connect-time timeout to an unreachable source DB is the failure `cdc_status` reports as a
    # degraded state; it must classify as a connection error so the endpoint doesn't capture it.
    @parameterized.expand(
        [
            ("connect_timeout", psycopg.errors.ConnectionTimeout("connection timeout expired"), True),
            ("operational", psycopg.OperationalError("connection refused"), True),
            ("ssh_tunnel", BaseSSHTunnelForwarderError("could not open tunnel"), True),
            ("host_policy", HostNotAllowedError("resolves to a private address"), True),
            ("ssl_required", SSLRequiredError("SSL/TLS connection is required"), True),
            ("programming_bug", ValueError("unexpected status shape"), False),
        ]
    )
    def test_classifies_connection_errors(self, _name: str, exc: BaseException, expected: bool) -> None:
        assert PostgresCDCAdapter().is_connection_error(exc) is expected
