from io import StringIO

from posthog.test.base import BaseTest
from unittest import mock

from django.core.management import CommandError, call_command

from parameterized import parameterized

from posthog.models import Team

from products.data_modeling.backend.logic.node_suspension import is_node_suspended
from products.data_modeling.backend.logic.saved_query_dag_sync import sync_saved_query_to_dag
from products.data_modeling.backend.models.data_modeling_job import DataModelingJobEngine
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.edge import Edge
from products.data_modeling.backend.models.node import Node
from products.data_modeling.backend.test.helpers import no_existing_schedules

TEMPORAL_CONNECT = "products.data_modeling.backend.logic.schedule_reconcile.async_connect"


class TestResyncSavedQueryLineage(BaseTest):
    def _view(self, name: str, sql: str, team: Team | None = None) -> DataWarehouseSavedQuery:
        view = DataWarehouseSavedQuery.objects.create(
            name=name, team=team or self.team, query={"query": sql, "kind": "HogQLQuery"}
        )
        sync_saved_query_to_dag(view, reconcile=False)
        return view

    def _parents(self, view: DataWarehouseSavedQuery) -> set[str]:
        return set(Edge.objects.filter(target__saved_query=view).values_list("source__name", flat=True))

    def _stale_health_view(self, team: Team | None = None) -> DataWarehouseSavedQuery:
        self._view("volumes", "SELECT event FROM events", team)
        self._view("revenue", "SELECT id FROM persons", team)
        health = self._view("health", "SELECT 1 FROM volumes CROSS JOIN revenue", team)
        Edge.objects.filter(target__saved_query=health, source__name="revenue").delete()
        return health

    @parameterized.expand([("dry_run", False), ("apply", True)])
    def test_rebuilds_an_edge_the_old_parser_dropped_only_with_apply(self, _name: str, apply: bool) -> None:
        health = self._stale_health_view()

        out = StringIO()
        with mock.patch(TEMPORAL_CONNECT, new=mock.AsyncMock(return_value=no_existing_schedules())):
            call_command("resync_saved_query_lineage", team_ids=[self.team.pk], apply=apply, stdout=out)

        self.assertIn("health", out.getvalue())
        self.assertIn("+revenue", out.getvalue())
        expected = {"volumes", "revenue"} if apply else {"volumes"}
        self.assertEqual(self._parents(health), expected)

    def test_apply_leaves_a_suspended_view_alone(self) -> None:
        health = self._stale_health_view()
        node = Node.objects.get(saved_query=health)
        node.properties = {
            **(node.properties or {}),
            "system": {
                "suspended": {
                    DataModelingJobEngine.CLICKHOUSE: {
                        "at": "2026-09-30T00:30:00+00:00",
                        "reason": "Code: 47. DB::Exception: Unknown expression identifier 'foo'",
                        "query_fingerprint": None,
                    }
                }
            },
        }
        node.save()

        with mock.patch(TEMPORAL_CONNECT, new=mock.AsyncMock(return_value=no_existing_schedules())):
            call_command("resync_saved_query_lineage", team_ids=[self.team.pk], apply=True, stdout=StringIO())

        node.refresh_from_db()
        self.assertTrue(is_node_suspended(node, DataModelingJobEngine.CLICKHOUSE))
        self.assertEqual(self._parents(health), {"volumes"})

    def test_apply_retries_a_failed_schedule_reconcile_when_edges_already_match(self) -> None:
        self._stale_health_view()
        errors = []
        for _ in range(2):
            err = StringIO()
            with mock.patch(TEMPORAL_CONNECT, new=mock.AsyncMock(side_effect=ConnectionError("temporal down"))):
                call_command(
                    "resync_saved_query_lineage", team_ids=[self.team.pk], apply=True, stdout=StringIO(), stderr=err
                )
            errors.append(err.getvalue())

        for error in errors:
            self.assertIn("FAILED to reconcile schedules", error)
            self.assertIn("temporal down", error)

    def test_shard_rebuilds_only_the_teams_it_owns(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        own_health = self._stale_health_view()
        other_health = self._stale_health_view(other_team)
        shards_separating_the_two_teams = abs(other_team.pk - self.team.pk) + 1

        with mock.patch(TEMPORAL_CONNECT, new=mock.AsyncMock(return_value=no_existing_schedules())):
            call_command(
                "resync_saved_query_lineage",
                apply=True,
                shards=shards_separating_the_two_teams,
                shard=self.team.pk % shards_separating_the_two_teams,
                stdout=StringIO(),
            )

        self.assertEqual(self._parents(own_health), {"volumes", "revenue"})
        self.assertEqual(self._parents(other_health), {"volumes"})

    @parameterized.expand([("zero_shards", 0, 0), ("negative_shard", 2, -1), ("shard_past_the_end", 2, 2)])
    def test_rejects_a_shard_outside_the_shard_count(self, _name: str, shards: int, shard: int) -> None:
        with self.assertRaises(CommandError):
            call_command("resync_saved_query_lineage", shards=shards, shard=shard, stdout=StringIO())
