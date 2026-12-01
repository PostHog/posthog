from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event
from typing import Any
from uuid import uuid4

from posthog.test.base import APIBaseTest, BaseTest, NonAtomicAPIBaseTest

from django.db import close_old_connections, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.models import Team
from posthog.test.waiting import wait_until

from products.event_definitions.backend.facade.contracts import DefinitionMetadata, DefinitionMetadataChange
from products.event_definitions.backend.logic.definition_metadata import (
    delete_retained_ee_rows_for_teams,
    update_definition_metadata,
)
from products.event_definitions.backend.models import (
    EventDefinition,
    EventDefinitionMetadata,
    PropertyDefinition,
    PropertyDefinitionMetadata,
)

_KINDS: list[tuple[str, Any, Any]] = [
    ("event", EventDefinition, EventDefinitionMetadata),
    ("property", PropertyDefinition, PropertyDefinitionMetadata),
]


def _set(**metadata: object) -> Callable[[DefinitionMetadata], DefinitionMetadataChange]:
    return lambda _current: DefinitionMetadataChange(metadata=metadata)


class TestUpdateDefinitionMetadata(BaseTest):
    def _writes_to(self, queries: CaptureQueriesContext, table: str) -> list[str]:
        return [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().startswith(("INSERT", "UPDATE", "DELETE")) and f'"{table}"' in query["sql"]
        ]

    @parameterized.expand(_KINDS)
    def test_django_reads_through_the_unscoped_manager(self, _kind, _base_model, metadata_model):
        assert metadata_model._default_manager.name == "all_teams"

    def test_metadata_keeps_the_team_of_a_definition_in_a_child_environment(self):
        child = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)
        definition = EventDefinition.objects.create(team=child, project_id=self.team.project_id, name="signed_up")

        update_definition_metadata("event", [definition.pk], _set(description="Child"), updated_by_id=None)

        metadata = EventDefinitionMetadata.objects.for_team(child.id, canonical=True).get(pk=definition.pk)
        assert metadata.team_id == child.id

    @parameterized.expand(_KINDS)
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

    @parameterized.expand(_KINDS)
    def test_a_change_of_none_leaves_the_row_alone(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")
        update_definition_metadata(kind, [definition.pk], _set(description="Kept"), updated_by_id=self.user.pk)
        updated_at = metadata_model.all_teams.get(pk=definition.pk).updated_at

        written = update_definition_metadata(kind, [definition.pk], lambda _current: None, updated_by_id=None)

        assert written == []
        row = metadata_model.all_teams.get(pk=definition.pk)
        assert (row.description, row.updated_at, row.updated_by_id) == ("Kept", updated_at, self.user.pk)

    @parameterized.expand(_KINDS)
    def test_a_write_skips_a_definition_that_does_not_exist(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")
        missing = EventDefinition().pk

        written = update_definition_metadata(
            kind, [missing, definition.pk], _set(description="Here"), updated_by_id=None
        )

        assert [write.after.definition_id for write in written] == [definition.pk]
        assert not metadata_model.all_teams.filter(pk=missing).exists()

    @parameterized.expand(_KINDS)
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


class TestDefinitionDeleteAPI(APIBaseTest):
    @parameterized.expand(_KINDS)
    def test_deleting_a_definition_without_metadata_does_not_create_it(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")

        with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(f"/api/projects/{self.team.id}/{kind}_definitions/{definition.pk}/")

        assert response.status_code == 204
        assert not base_model.objects.filter(pk=definition.pk).exists()
        assert [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().startswith(("INSERT", "UPDATE")) and metadata_model._meta.db_table in query["sql"]
        ] == []


_RETAINED_TABLES = {
    "event": ("ee_enterpriseeventdefinition", "eventdefinition_ptr_id"),
    "property": ("ee_enterprisepropertydefinition", "propertydefinition_ptr_id"),
}


def _plant_retained_row(kind: str, definition_id: Any) -> None:
    table, link_column = _RETAINED_TABLES[kind]
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} ({link_column}, description, updated_at, verified) VALUES (%s, 'old', now(), false)",
            [definition_id],
        )


def _retained_ids(kind: str) -> set[str]:
    table, link_column = _RETAINED_TABLES[kind]
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {link_column}::text FROM {table}")
        return {row[0] for row in cursor.fetchall()}


class TestRetainedEnterpriseRowDeletes(APIBaseTest):
    @parameterized.expand(_KINDS)
    def test_deleting_a_definition_deletes_its_retained_row(self, kind, base_model, _metadata_model):
        deleted = base_model.objects.create(team=self.team, name="signed_up")
        kept = base_model.objects.create(team=self.team, name="logged_in")
        _plant_retained_row(kind, deleted.pk)
        _plant_retained_row(kind, kept.pk)

        response = self.client.delete(f"/api/projects/{self.team.id}/{kind}_definitions/{deleted.pk}/")

        assert response.status_code == 204
        assert _retained_ids(kind) == {str(kept.pk)}

    @parameterized.expand([(1,), (10000,)])
    def test_a_team_purge_deletes_only_that_teams_retained_rows(self, batch_size: int):
        other_team = Team.objects.create(organization=self.organization)
        for kind, base_model, _metadata_model in _KINDS:
            for team in (self.team, self.team, other_team):
                _plant_retained_row(kind, base_model.objects.create(team=team, name=f"{team.pk}_{uuid4()}").pk)

        delete_retained_ee_rows_for_teams([self.team.id], batch_size=batch_size)

        for kind, base_model, _metadata_model in _KINDS:
            assert _retained_ids(kind) == {
                str(pk) for pk in base_model.objects.filter(team=other_team).values_list("pk", flat=True)
            }


class TestDefinitionDeleteWithConcurrentWrites(NonAtomicAPIBaseTest):
    """A delete request and a write of the same definition, each in its own connection."""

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
    def test_a_delete_during_the_first_metadata_write_leaves_no_metadata_row(self, kind, base_model, metadata_model):
        definition = base_model.objects.create(team=self.team, name="signed_up")
        written, release_write = Event(), Event()

        def write_and_hold_the_transaction() -> int:
            with transaction.atomic():
                writes = update_definition_metadata(
                    kind, [definition.pk], _set(description="First"), updated_by_id=None
                )
                written.set()
                release_write.wait(timeout=10)
            return len(writes)

        with ThreadPoolExecutor(max_workers=2) as executor:
            writing = executor.submit(self._in_own_connection, write_and_hold_the_transaction)
            assert written.wait(timeout=10)
            try:
                deleting = executor.submit(self._in_own_connection, partial(self._delete, kind, definition.pk))
                self._wait_for_a_blocked_backend()
            finally:
                release_write.set()
            assert writing.result(timeout=15) == 1
            assert deleting.result(timeout=15) == 204

        assert not base_model.objects.filter(pk=definition.pk).exists()
        # The delete waits for the write's lock on the definition row, so it sees the metadata row the write inserted
        assert not metadata_model.all_teams.filter(pk=definition.pk).exists()
