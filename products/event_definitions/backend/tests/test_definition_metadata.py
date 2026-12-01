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

from products.event_definitions.backend.logic.definition_metadata import (
    batch_definition_metadata_copies,
    copy_definition_metadata,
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
        assert "0 rows changed" in rerun.getvalue().splitlines()[-1]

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
