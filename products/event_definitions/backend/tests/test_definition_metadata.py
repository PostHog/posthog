from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from io import StringIO
from threading import Event
from typing import Any

from posthog.test.base import APIBaseTest, BaseTest, NonAtomicAPIBaseTest
from unittest.mock import patch

from django.core.management import call_command
from django.db import OperationalError, close_old_connections, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import psycopg.errors
from parameterized import parameterized

from posthog.models import Team
from posthog.test.waiting import wait_until

from products.event_definitions.backend.facade.contracts import DefinitionMetadata, DefinitionMetadataChange
from products.event_definitions.backend.logic.definition_metadata import (
    batch_definition_metadata_copies,
    copy_definition_metadata,
    update_definition_metadata,
)
from products.event_definitions.backend.models import (
    EventDefinition,
    EventDefinitionMetadata,
    PropertyDefinition,
    PropertyDefinitionMetadata,
)

from ee.models.event_definition import EnterpriseEventDefinition
from ee.models.property_definition import EnterprisePropertyDefinition

_KINDS = [
    ("event", EnterpriseEventDefinition, EventDefinitionMetadata),
    ("property", EnterprisePropertyDefinition, PropertyDefinitionMetadata),
]

_BASE_KINDS = [
    ("event", EventDefinition, EventDefinitionMetadata),
    ("property", PropertyDefinition, PropertyDefinitionMetadata),
]


def _set(**metadata: object) -> Callable[[DefinitionMetadata], DefinitionMetadataChange]:
    return lambda _current: DefinitionMetadataChange(metadata=metadata)


def _django_deadlock_error() -> OperationalError:
    """A deadlock as Django raises it: its OperationalError wraps the psycopg error."""
    error = OperationalError("deadlock detected")
    error.__cause__ = psycopg.errors.DeadlockDetected("deadlock detected")
    return error


class TestDefinitionMetadataCopy(BaseTest):
    def _metadata(self, metadata_model, definition_id, team_id=None):
        return metadata_model.objects.for_team(team_id or self.team.id, canonical=True).get(pk=definition_id)

    @parameterized.expand(_KINDS)
    def test_saving_a_definition_copies_every_metadata_column(self, kind, enterprise_model, metadata_model):
        extra = {"owner": self.user, "default_columns": ["event", "person"]} if kind == "event" else {}
        with self.captureOnCommitCallbacks(execute=True):
            definition = enterprise_model.objects.create(
                team=self.team,
                name="signed_up",
                description="A user finished sign up",
                updated_by=self.user,
                verified=True,
                verified_at=timezone.now(),
                verified_by=self.user,
                hidden=False,
                **extra,
            )

        stored = enterprise_model.objects.get(pk=definition.pk)
        metadata = self._metadata(metadata_model, definition.pk)
        copied_columns = [field.attname for field in metadata_model._meta.concrete_fields if not field.primary_key]
        assert {column: getattr(metadata, column) for column in copied_columns} == {
            column: getattr(stored, column) for column in copied_columns
        }

    def test_a_partial_save_copies_the_stored_row_not_the_stale_instance(self):
        with self.captureOnCommitCallbacks(execute=True):
            definition = EnterpriseEventDefinition.objects.create(team=self.team, name="signed_up")
            stale = EnterpriseEventDefinition.objects.get(pk=definition.pk)
            other = EnterpriseEventDefinition.objects.get(pk=definition.pk)
            other.description = "Changed in another request"
            other.save()

            stale.verified = True
            stale.save(update_fields=["verified"])

        metadata = self._metadata(EventDefinitionMetadata, definition.pk)
        assert (metadata.description, metadata.verified) == ("Changed in another request", True)

    def test_metadata_keeps_the_team_of_a_definition_in_a_child_environment(self):
        child = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)
        with self.captureOnCommitCallbacks(execute=True):
            definition = EnterpriseEventDefinition.objects.create(
                team=child, project_id=self.team.project_id, name="signed_up"
            )

        assert self._metadata(EventDefinitionMetadata, definition.pk, team_id=child.id).team_id == child.id

    def test_a_failed_copy_does_not_fail_the_edit(self):
        with connection.cursor() as cursor:
            cursor.execute(
                f"ALTER TABLE {EventDefinitionMetadata._meta.db_table} RENAME TO event_definitions_metadata_gone"
            )

        with (
            patch("products.event_definitions.backend.logic.definition_metadata.capture_exception") as capture,
            self.captureOnCommitCallbacks(execute=True),
        ):
            definition = EnterpriseEventDefinition.objects.create(team=self.team, name="signed_up", description="Kept")

        assert EnterpriseEventDefinition.objects.get(pk=definition.pk).description == "Kept"
        capture.assert_called_once()

    def test_saves_in_a_batch_copy_in_one_statement_per_kind_after_the_commit(self):
        with (
            patch(
                "products.event_definitions.backend.logic.definition_metadata.copy_definition_metadata",
                wraps=copy_definition_metadata,
            ) as copy,
            self.captureOnCommitCallbacks(execute=True),
        ):
            with transaction.atomic(), batch_definition_metadata_copies():
                events = [EnterpriseEventDefinition.objects.create(team=self.team, name=f"e_{i}") for i in range(3)]
                prop = EnterprisePropertyDefinition.objects.create(team=self.team, name="plan")
                copy.assert_not_called()

        assert sorted((kind, len(ids)) for kind, ids in (call.args for call in copy.call_args_list)) == [
            ("event", 3),
            ("property", 1),
        ]
        assert self._metadata(PropertyDefinitionMetadata, prop.pk)
        assert all(self._metadata(EventDefinitionMetadata, event.pk) for event in events)

    @parameterized.expand(_KINDS)
    def test_django_reads_through_the_unscoped_manager(self, _kind, _enterprise_model, metadata_model):
        assert metadata_model._default_manager.name == "all_teams"

    @parameterized.expand(_KINDS)
    def test_backfill_copies_earlier_rows_in_batches_and_resumes(self, kind, enterprise_model, metadata_model):
        ids = sorted(str(enterprise_model.objects.create(team=self.team, name=f"name_{i}").pk) for i in range(3))

        def copied_ids() -> list[str]:
            scoped = metadata_model.objects.for_team(self.team.id, canonical=True)
            return sorted(str(pk) for pk in scoped.values_list("pk", flat=True))

        options = {"kind": kind, "batch_size": 2, "sleep_seconds": 0, "stdout": StringIO()}
        call_command("backfill_definition_metadata", max_batches=1, **options)
        assert copied_ids() == ids[:2]

        call_command("backfill_definition_metadata", start_after=ids[1], **options)
        assert copied_ids() == ids

        rerun = StringIO()
        call_command("backfill_definition_metadata", **{**options, "stdout": rerun})
        assert "0 rows added" in rerun.getvalue().splitlines()[-1]

    @parameterized.expand(_KINDS)
    def test_a_copy_never_overwrites_an_edit_of_the_metadata(self, kind, enterprise_model, metadata_model):
        definition = enterprise_model.objects.create(team=self.team, name="signed_up", description="From ee")
        copy_definition_metadata(kind, [definition.pk])
        update_definition_metadata(kind, [definition.pk], _set(description="Edited"), updated_by_id=None)

        # The edit wrote only the metadata row, so the ee row still holds the old description
        call_command("backfill_definition_metadata", kind=kind, sleep_seconds=0, stdout=StringIO())

        assert metadata_model.all_teams.get(pk=definition.pk).description == "Edited"

    @parameterized.expand(
        [
            ("deadlock", _django_deadlock_error(), 2, None),
            ("not transient", ValueError("bad batch"), 1, ValueError),
        ]
    )
    def test_backfill_retries_a_batch_only_after_a_transient_error(self, _name, error, calls, raised):
        EnterpriseEventDefinition.objects.create(team=self.team, name="signed_up")
        with patch(
            "products.event_definitions.backend.management.commands.backfill_definition_metadata.copy_definition_metadata",
            side_effect=[error, 1],
        ) as copy:
            run = partial(
                call_command, "backfill_definition_metadata", kind="event", sleep_seconds=0, stdout=StringIO()
            )
            if raised:
                with self.assertRaises(raised):
                    run()
            else:
                run()

        assert copy.call_count == calls

    def test_backfill_drops_the_connection_before_a_retry_outside_a_transaction(self):
        EnterpriseEventDefinition.objects.create(team=self.team, name="signed_up")
        command = "products.event_definitions.backend.management.commands.backfill_definition_metadata"
        with (
            patch(f"{command}.copy_definition_metadata", side_effect=[_django_deadlock_error(), 1]),
            patch(f"{command}.connection", in_atomic_block=False) as command_connection,
        ):
            call_command("backfill_definition_metadata", kind="event", sleep_seconds=0, stdout=StringIO())

        command_connection.close_if_unusable_or_obsolete.assert_called_once()


class TestUpdateDefinitionMetadata(BaseTest):
    def _writes_to(self, queries: CaptureQueriesContext, table: str) -> list[str]:
        return [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().startswith(("INSERT", "UPDATE", "DELETE")) and f'"{table}"' in query["sql"]
        ]

    @parameterized.expand(_BASE_KINDS)
    def test_a_write_creates_the_metadata_row_in_the_team_of_the_definition(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")

        written = update_definition_metadata(
            kind,
            [definition.pk],
            _set(description="A user finished sign up", verified=True),
            updated_by_id=self.user.pk,
        )

        [write] = written
        before, after = write.before, write.after
        assert (before.description, before.verified, before.updated_at) == ("", False, None)
        row = metadata_model.all_teams.get(pk=definition.pk)
        assert (row.team_id, row.description, row.verified, row.updated_by_id) == (
            self.team.id,
            "A user finished sign up",
            True,
            self.user.pk,
        )
        assert row.updated_at is not None and after.updated_at == row.updated_at

    @parameterized.expand(_BASE_KINDS)
    def test_a_change_of_none_leaves_the_row_alone(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")
        update_definition_metadata(kind, [definition.pk], _set(description="Kept"), updated_by_id=self.user.pk)
        updated_at = metadata_model.all_teams.get(pk=definition.pk).updated_at

        written = update_definition_metadata(kind, [definition.pk], lambda _current: None, updated_by_id=None)

        assert written == []
        row = metadata_model.all_teams.get(pk=definition.pk)
        assert (row.description, row.updated_at, row.updated_by_id) == ("Kept", updated_at, self.user.pk)

    @parameterized.expand(_BASE_KINDS)
    def test_a_write_skips_a_definition_that_does_not_exist(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")
        missing = EventDefinition().pk

        written = update_definition_metadata(
            kind, [missing, definition.pk], _set(description="Here"), updated_by_id=None
        )

        assert [write.after.definition_id for write in written] == [definition.pk]
        assert not metadata_model.all_teams.filter(pk=missing).exists()

    @parameterized.expand(_BASE_KINDS)
    def test_a_metadata_write_reads_the_definition_row_without_writing_it(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")

        with CaptureQueriesContext(connection) as queries:
            update_definition_metadata(kind, [definition.pk], _set(hidden=True), updated_by_id=None)

        assert self._writes_to(queries, base_model._meta.db_table) == []
        [lock] = [query["sql"] for query in queries.captured_queries if "FOR KEY SHARE" in query["sql"]]
        assert base_model._meta.db_table in lock

    def test_a_definition_change_writes_only_the_named_columns(self):
        definition = EventDefinition.objects.create(team=self.team, name="signed_up")
        stopped_at = timezone.now()

        with CaptureQueriesContext(connection) as queries:
            update_definition_metadata(
                "event",
                [definition.pk],
                lambda _current: DefinitionMetadataChange(
                    metadata={"hidden": True}, definition={"scheduled_deletion_at": stopped_at}
                ),
                updated_by_id=None,
                update_definitions=True,
            )

        # Ingestion writes last_seen_at on the same row, so the write must not set it from a stale copy
        [update] = self._writes_to(queries, EventDefinition._meta.db_table)
        assert '"scheduled_deletion_at"' in update and '"last_seen_at"' not in update
        definition.refresh_from_db()
        assert definition.scheduled_deletion_at == stopped_at

    @parameterized.expand(
        [
            ("unknown metadata field", DefinitionMetadataChange(metadata={"name": "renamed"}), True),
            ("unknown definition field", DefinitionMetadataChange(metadata={}, definition={"name": "renamed"}), True),
            (
                "definition field without update_definitions",
                DefinitionMetadataChange(metadata={}, definition={"scheduled_deletion_at": None}),
                False,
            ),
        ]
    )
    def test_a_change_outside_the_allowed_fields_is_refused(self, _name, change, update_definitions):
        definition = EventDefinition.objects.create(team=self.team, name="signed_up")

        with self.assertRaises(ValueError):
            update_definition_metadata(
                "event",
                [definition.pk],
                lambda _current: change,
                updated_by_id=None,
                update_definitions=update_definitions,
            )

        assert not EventDefinitionMetadata.all_teams.filter(pk=definition.pk).exists()

    @parameterized.expand(_BASE_KINDS)
    def test_a_definition_read_with_its_metadata_cannot_be_saved(self, kind, base_model, _metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")
        enterprise_model = EnterpriseEventDefinition if kind == "event" else EnterprisePropertyDefinition
        instance = enterprise_model.from_metadata(definition, None)

        with self.assertRaises(RuntimeError):
            instance.save()

        assert (instance.description, instance.verified, instance.hidden) == ("", False, False)
        assert not enterprise_model.objects.filter(pk=definition.pk).exists()


class TestDefinitionDeleteAPI(APIBaseTest):
    @parameterized.expand(
        [
            ("event", EventDefinition, EnterpriseEventDefinition, EventDefinitionMetadata),
            ("property", PropertyDefinition, EnterprisePropertyDefinition, PropertyDefinitionMetadata),
        ]
    )
    def test_deleting_a_definition_without_an_ee_row_does_not_create_one(
        self, kind, base_model, enterprise_model, metadata_model
    ):
        definition = base_model.objects.create(team=self.team, name="signed_up")

        with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(f"/api/projects/{self.team.id}/{kind}_definitions/{definition.pk}/")

        assert response.status_code == 204
        assert not base_model.objects.filter(pk=definition.pk).exists()
        tables = (enterprise_model._meta.db_table, metadata_model._meta.db_table)
        assert [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().startswith(("INSERT", "UPDATE")) and any(table in query["sql"] for table in tables)
        ] == []


class TestDefinitionDeleteWithConcurrentWrites(NonAtomicAPIBaseTest):
    """A delete request and a copy or save of the same definition, each in its own connection."""

    CLASS_DATA_LEVEL_SETUP = False

    def _wait_for_a_blocked_backend(self) -> None:
        def blocked_backends() -> int:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
                )
                return cursor.fetchone()[0]

        wait_until(lambda: blocked_backends() > 0, timeout=10, message="no backend waited for a lock")

    def _in_own_connection(self, work: Callable[[], Any]) -> Any:
        close_old_connections()
        try:
            return work()
        finally:
            close_old_connections()

    def _delete(self, kind: str, definition_id: Any) -> int:
        return self.client.delete(f"/api/projects/{self.team.id}/{kind}_definitions/{definition_id}/").status_code

    def _run_during_the_delete(
        self, kind: str, definition_id: Any, paused_table: str, work: Callable[[], Any]
    ) -> tuple[int, Any]:
        """Start `work` while the delete request waits before it deletes from `paused_table`.

        The delete continues once `work` waits for a lock. Returns the status of the delete and the result of `work`.
        """
        paused, resume = Event(), Event()

        def pause(execute, sql, params, many, context):
            if sql.startswith(f'DELETE FROM "{paused_table}"'):
                paused.set()
                resume.wait(timeout=10)
            return execute(sql, params, many, context)

        def delete_with_a_pause() -> int:
            with connection.execute_wrapper(pause):
                return self._delete(kind, definition_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            deleting = executor.submit(self._in_own_connection, delete_with_a_pause)
            assert paused.wait(timeout=10)
            try:
                working = executor.submit(self._in_own_connection, work)
                self._wait_for_a_blocked_backend()
            finally:
                resume.set()
            return deleting.result(timeout=15), working.result(timeout=15)

    @parameterized.expand(_KINDS)
    def test_a_copy_that_starts_during_the_delete_waits_for_it(self, kind, enterprise_model, metadata_model):
        definition = enterprise_model.objects.create(team=self.team, name="signed_up")
        assert metadata_model.all_teams.filter(pk=definition.pk).exists()

        # The cascade deletes the metadata row before the ee row. Before the fix, the copy then locked the
        # ee row and waited for the metadata row, and the delete waited for the ee row: "deadlock detected".
        status, copied = self._run_during_the_delete(
            kind,
            definition.pk,
            enterprise_model._meta.db_table,
            partial(copy_definition_metadata, kind, [definition.pk]),
        )

        assert (status, copied) == (204, 0)
        assert not enterprise_model.objects.filter(pk=definition.pk).exists()
        assert not metadata_model.all_teams.filter(pk=definition.pk).exists()

    @parameterized.expand(_KINDS)
    def test_a_save_that_starts_during_the_delete_waits_for_it(self, kind, enterprise_model, _metadata_model):
        definition = enterprise_model.objects.create(team=self.team, name="signed_up")
        definition.description = "Edited"
        definition_table = enterprise_model._meta.pk.remote_field.model._meta.db_table

        # The cascade deletes the ee row before the definition row. Before the fix, the save then locked the
        # definition row and waited for the ee row, and the delete waited for the definition row.
        status, _ = self._run_during_the_delete(kind, definition.pk, definition_table, definition.save)

        # The save did not fail. It then inserts the rows again, as any save after a delete does.
        assert status == 204

    @parameterized.expand(_BASE_KINDS)
    def test_a_metadata_write_that_starts_during_the_delete_waits_for_it(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")
        update_definition_metadata(kind, [definition.pk], _set(description="Before"), updated_by_id=None)

        # The cascade deletes the metadata row first. The write waits for the lock on the definition row,
        # then finds no definition, so it neither fails nor leaves a metadata row behind.
        status, written = self._run_during_the_delete(
            kind,
            definition.pk,
            metadata_model._meta.db_table,
            partial(update_definition_metadata, kind, [definition.pk], _set(description="After"), updated_by_id=None),
        )

        assert (status, written) == (204, [])
        assert not metadata_model.all_teams.filter(pk=definition.pk).exists()

    def test_ingestion_updates_the_definition_row_during_a_metadata_write(self):
        definition = EventDefinition.objects.create(team=self.team, name="signed_up")
        written, release = Event(), Event()

        def write_and_hold() -> None:
            with transaction.atomic():
                update_definition_metadata("event", [definition.pk], _set(description="Edited"), updated_by_id=None)
                written.set()
                release.wait(timeout=10)

        def ingest() -> int:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '2s'")
                cursor.execute("UPDATE posthog_eventdefinition SET last_seen_at = now() WHERE id = %s", [definition.pk])
                return cursor.rowcount

        with ThreadPoolExecutor(max_workers=2) as executor:
            writing = executor.submit(self._in_own_connection, write_and_hold)
            assert written.wait(timeout=10)
            try:
                # A metadata write holds FOR KEY SHARE on the definition row, which ingestion's update doesn't wait for
                assert executor.submit(self._in_own_connection, ingest).result(timeout=10) == 1
            finally:
                release.set()
            writing.result(timeout=15)

    @parameterized.expand(_KINDS)
    def test_a_delete_during_the_first_copy_leaves_no_metadata_row(self, kind, enterprise_model, metadata_model):
        definition = enterprise_model.objects.create(team=self.team, name="signed_up")
        metadata_model.all_teams.filter(pk=definition.pk).delete()
        copied, release_copy = Event(), Event()

        def copy_and_hold_the_transaction() -> int:
            with transaction.atomic():
                count = copy_definition_metadata(kind, [definition.pk])
                copied.set()
                release_copy.wait(timeout=10)
            return count

        with ThreadPoolExecutor(max_workers=2) as executor:
            copying = executor.submit(self._in_own_connection, copy_and_hold_the_transaction)
            assert copied.wait(timeout=10)
            try:
                deleting = executor.submit(self._in_own_connection, partial(self._delete, kind, definition.pk))
                self._wait_for_a_blocked_backend()
            finally:
                release_copy.set()
            assert copying.result(timeout=15) == 1
            assert deleting.result(timeout=15) == 204

        assert not enterprise_model.objects.filter(pk=definition.pk).exists()
        # Before the fix, the delete did not see the uncommitted metadata row, which then outlived its definition
        assert not metadata_model.all_teams.filter(pk=definition.pk).exists()
