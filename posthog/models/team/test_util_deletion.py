from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.models.team import Team
from posthog.models.team.util import (
    RETIRED_CORE_EVENT_TABLES,
    RETIRED_LOOP_TABLES,
    RETIRED_WAREHOUSE_SOURCE_INPUTS_BACKUP_TABLES,
    TeamPurgeStopped,
    _delete_event_definitions_for_teams,
    _delete_event_properties_for_teams,
    _delete_group_type_mappings_for_teams,
    _delete_groups_for_teams,
    _delete_hash_key_overrides_for_teams,
    _delete_misc_small_tables_for_teams,
    _delete_retired_loops_for_teams,
    _delete_retired_warehouse_source_inputs_backups_for_teams,
    delete_team_records,
)

from products.event_definitions.backend.facade.api import get_definition_metadata
from products.event_definitions.backend.facade.testing import set_definition_metadata
from products.event_definitions.backend.models import EventDefinition, EventProperty

_CLIENT_PATCH = "posthog.personhog_client.client.get_personhog_client"


class TestDeleteRetiredLoopsForTeams(SimpleTestCase):
    @patch("posthog.models.team.util.connections")
    def test_deletes_existing_tables_child_first(self, mock_connections):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchone.side_effect = [(table,) for table in RETIRED_LOOP_TABLES]
        cursor.rowcount = 0
        mock_connections.__getitem__.return_value.cursor.return_value = cursor

        _delete_retired_loops_for_teams([1, 2])

        delete_statements = [call.args for call in cursor.execute.call_args_list if call.args[0].startswith("DELETE")]
        assert [args[0].split('"')[1] for args in delete_statements] == list(RETIRED_LOOP_TABLES)
        assert all(args[1] == [[1, 2], 10000] for args in delete_statements)

    @patch("posthog.models.team.util.connections")
    def test_skips_tables_that_no_longer_exist(self, mock_connections):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchone.side_effect = [(None,) for _ in RETIRED_LOOP_TABLES]
        mock_connections.__getitem__.return_value.cursor.return_value = cursor

        _delete_retired_loops_for_teams([1])

        assert not any(call.args[0].startswith("DELETE") for call in cursor.execute.call_args_list)


class TestDeleteRetiredWarehouseSourceInputsBackupsForTeams(SimpleTestCase):
    @patch("posthog.models.team.util.connections")
    def test_deletes_the_teams_backup_rows(self, mock_connections):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchone.side_effect = [(table,) for table in RETIRED_WAREHOUSE_SOURCE_INPUTS_BACKUP_TABLES]
        cursor.rowcount = 0
        mock_connections.__getitem__.return_value.cursor.return_value = cursor

        _delete_retired_warehouse_source_inputs_backups_for_teams([1, 2])

        delete_statements = [call.args for call in cursor.execute.call_args_list if call.args[0].startswith("DELETE")]
        assert [args[0].split('"')[1] for args in delete_statements] == [
            "warehouse_sources_externaldatasourceinputsbackup"
        ]
        assert all(args[1] == [[1, 2], 10000] for args in delete_statements)


class TestDeleteGroupsForTeams(SimpleTestCase):
    @patch(_CLIENT_PATCH)
    def test_deletes_via_personhog_per_team(self, mock_get_client):
        mock_client = MagicMock()
        resp = MagicMock()
        resp.deleted_count = 0
        mock_client.delete_groups_batch_for_team.return_value = resp
        mock_get_client.return_value = mock_client

        _delete_groups_for_teams([1, 2, 3])

        assert mock_client.delete_groups_batch_for_team.call_count == 3
        req = mock_client.delete_groups_batch_for_team.call_args[0][0]
        assert req.batch_size == 10000

    @patch(_CLIENT_PATCH)
    def test_loops_until_zero_deleted(self, mock_get_client):
        mock_client = MagicMock()
        resp1 = MagicMock()
        resp1.deleted_count = 10000
        resp2 = MagicMock()
        resp2.deleted_count = 500
        resp3 = MagicMock()
        resp3.deleted_count = 0
        mock_client.delete_groups_batch_for_team.side_effect = [resp1, resp2, resp3]
        mock_get_client.return_value = mock_client

        _delete_groups_for_teams([42])

        assert mock_client.delete_groups_batch_for_team.call_count == 3

    @patch(_CLIENT_PATCH)
    def test_empty_list_does_nothing(self, mock_get_client):
        _delete_groups_for_teams([])

        mock_get_client.return_value.delete_groups_batch_for_team.assert_not_called()


class TestDeleteGroupTypeMappingsForTeams(SimpleTestCase):
    @patch(_CLIENT_PATCH)
    def test_deletes_via_personhog_per_team(self, mock_get_client):
        mock_client = MagicMock()
        resp = MagicMock()
        resp.deleted_count = 0
        mock_client.delete_group_type_mappings_batch_for_team.return_value = resp
        mock_get_client.return_value = mock_client

        _delete_group_type_mappings_for_teams([1, 2, 3])

        assert mock_client.delete_group_type_mappings_batch_for_team.call_count == 3
        req = mock_client.delete_group_type_mappings_batch_for_team.call_args[0][0]
        assert req.batch_size == 10000

    @patch(_CLIENT_PATCH)
    def test_loops_until_zero_deleted(self, mock_get_client):
        mock_client = MagicMock()
        resp1 = MagicMock()
        resp1.deleted_count = 5
        resp2 = MagicMock()
        resp2.deleted_count = 0
        mock_client.delete_group_type_mappings_batch_for_team.side_effect = [resp1, resp2]
        mock_get_client.return_value = mock_client

        _delete_group_type_mappings_for_teams([42])

        assert mock_client.delete_group_type_mappings_batch_for_team.call_count == 2

    @patch(_CLIENT_PATCH)
    def test_empty_list_does_nothing(self, mock_get_client):
        _delete_group_type_mappings_for_teams([])

        mock_get_client.return_value.delete_group_type_mappings_batch_for_team.assert_not_called()


class TestDeleteHashKeyOverridesForTeams(SimpleTestCase):
    @patch(_CLIENT_PATCH)
    def test_deletes_via_personhog(self, mock_get_client):
        mock_client = MagicMock()
        resp = MagicMock()
        resp.deleted_count = 0
        mock_client.delete_hash_key_overrides_by_teams.return_value = resp
        mock_get_client.return_value = mock_client

        _delete_hash_key_overrides_for_teams([1, 2, 3])

        assert mock_client.delete_hash_key_overrides_by_teams.call_count == 1
        req = mock_client.delete_hash_key_overrides_by_teams.call_args[0][0]
        assert list(req.team_ids) == [1, 2, 3]
        assert req.batch_size == 2000

    @patch(_CLIENT_PATCH)
    def test_loops_until_zero_deleted(self, mock_get_client):
        mock_client = MagicMock()
        resp1 = MagicMock()
        resp1.deleted_count = 10000
        resp2 = MagicMock()
        resp2.deleted_count = 3
        resp3 = MagicMock()
        resp3.deleted_count = 0
        mock_client.delete_hash_key_overrides_by_teams.side_effect = [resp1, resp2, resp3]
        mock_get_client.return_value = mock_client

        _delete_hash_key_overrides_for_teams([42])

        assert mock_client.delete_hash_key_overrides_by_teams.call_count == 3

    @patch(_CLIENT_PATCH)
    def test_empty_list_does_nothing(self, mock_get_client):
        _delete_hash_key_overrides_for_teams([])

        mock_get_client.return_value.delete_hash_key_overrides_by_teams.assert_not_called()


@patch("posthog.models.team.util.time.sleep")
class TestDeleteEventPropertiesForTeams(BaseTest):
    def _create_event_properties(self, team: Team) -> None:
        # Three rows share one property, so small batches end inside a run of equal property names.
        pairs = [("e1", "shared"), ("e2", "shared"), ("e3", "shared"), ("e1", "a"), ("e2", "z")]
        EventProperty.objects.bulk_create(EventProperty(team=team, event=e, property=p) for e, p in pairs)

    @parameterized.expand([(1,), (2,), (3,), (10000,)])
    def test_deletes_every_row_of_the_team_and_no_other(self, _sleep: MagicMock, batch_size: int) -> None:
        other_team = Team.objects.create(organization=self.organization)
        self._create_event_properties(self.team)
        self._create_event_properties(other_team)

        _delete_event_properties_for_teams([self.team.id], batch_size=batch_size)

        assert not EventProperty.objects.filter(team_id=self.team.id).exists()
        assert EventProperty.objects.filter(team_id=other_team.id).count() == 5

    def test_stop_ends_the_purge_between_batches(self, _sleep: MagicMock) -> None:
        self._create_event_properties(self.team)
        stops = iter([False, True])

        with self.assertRaises(TeamPurgeStopped):
            _delete_event_properties_for_teams([self.team.id], should_stop=lambda: next(stops), batch_size=2)

        assert EventProperty.objects.filter(team_id=self.team.id).count() == 3


@patch("posthog.models.team.util.time.sleep")
class TestDeleteEventDefinitionsForTeams(BaseTest):
    def _create_event_definitions(self, team: Team) -> EventDefinition:
        EventDefinition.objects.bulk_create(EventDefinition(team=team, name=f"event_{i}") for i in range(4))
        described = EventDefinition.objects.create(team=team, name="described_event")
        set_definition_metadata("event", described.id, description="described")
        return described

    @parameterized.expand([(1,), (2,), (10000,)])
    def test_deletes_every_definition_of_the_team_and_no_other(self, _sleep: MagicMock, batch_size: int) -> None:
        other_team = Team.objects.create(organization=self.organization)
        deleted = self._create_event_definitions(self.team)
        kept = self._create_event_definitions(other_team)

        _delete_event_definitions_for_teams([self.team.id], batch_size=batch_size)

        assert not EventDefinition.objects.filter(team_id=self.team.id).exists()
        assert EventDefinition.objects.filter(team_id=other_team.id).count() == 5
        assert get_definition_metadata("event", [deleted.id, kept.id]).keys() == {str(kept.id)}

    def test_stop_ends_the_purge_between_batches(self, _sleep: MagicMock) -> None:
        self._create_event_definitions(self.team)
        stops = iter([False, True])

        with self.assertRaises(TeamPurgeStopped):
            _delete_event_definitions_for_teams([self.team.id], should_stop=lambda: next(stops), batch_size=2)

        assert EventDefinition.objects.filter(team_id=self.team.id).count() == 3

    def test_misc_small_tables_step_deletes_the_retained_ee_rows(self, _sleep: MagicMock) -> None:
        described = self._create_event_definitions(self.team)
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO ee_enterpriseeventdefinition (eventdefinition_ptr_id, description, updated_at, verified) "
                "VALUES (%s, 'old', now(), false)",
                [described.id],
            )

            _delete_misc_small_tables_for_teams([self.team.id])

            cursor.execute(
                "SELECT count(*) FROM ee_enterpriseeventdefinition WHERE eventdefinition_ptr_id = %s", [described.id]
            )
            assert cursor.fetchone()[0] == 0

    def test_the_team_records_step_deletes_the_retained_ee_rows(self, _sleep: MagicMock) -> None:
        team = Team.objects.create(organization=self.organization)
        described = self._create_event_definitions(team)
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO ee_enterpriseeventdefinition (eventdefinition_ptr_id, description, updated_at, verified) "
                "VALUES (%s, 'old', now(), false)",
                [described.id],
            )

            delete_team_records([team.id])

            cursor.execute(
                "SELECT count(*) FROM ee_enterpriseeventdefinition WHERE eventdefinition_ptr_id = %s", [described.id]
            )
            assert cursor.fetchone()[0] == 0

    def test_misc_small_tables_step_deletes_event_definitions(self, _sleep: MagicMock) -> None:
        self._create_event_definitions(self.team)

        _delete_misc_small_tables_for_teams([self.team.id])

        assert not EventDefinition.objects.filter(team_id=self.team.id).exists()


@patch("posthog.models.team.util.time.sleep")
class TestDeleteRetiredCoreEventsForTeams(BaseTest):
    def _count_rows(self, cursor, table: str, team_id: int) -> int:
        cursor.execute(f'SELECT count(*) FROM "{table}" WHERE team_id = %s', [team_id])
        return cursor.fetchone()[0]

    def test_misc_small_tables_step_deletes_the_teams_core_events_and_goal_mappings(self, _sleep: MagicMock) -> None:
        other_team = Team.objects.create(organization=self.organization)
        with connection.cursor() as cursor:
            for team in (self.team, other_team):
                cursor.execute(
                    "INSERT INTO posthog_coreevent (id, team_id, name, description, category, filter, created_at, updated_at) "
                    "VALUES (gen_random_uuid(), %s, 'Signed up', '', 'acquisition', '{}', now(), now()) RETURNING id",
                    [team.id],
                )
                core_event_id = cursor.fetchone()[0]
                cursor.execute(
                    "INSERT INTO posthog_marketinganalyticsgoalmapping "
                    "(id, team_id, core_event_id, schema_map, created_at, updated_at) "
                    "VALUES (gen_random_uuid(), %s, %s, '{}', now(), now())",
                    [team.id, core_event_id],
                )

            _delete_misc_small_tables_for_teams([self.team.id])

            for table in RETIRED_CORE_EVENT_TABLES:
                assert self._count_rows(cursor, table, self.team.id) == 0
                assert self._count_rows(cursor, table, other_team.id) == 1
