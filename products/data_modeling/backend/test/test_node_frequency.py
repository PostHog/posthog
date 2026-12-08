import itertools
from datetime import datetime, timedelta

import pytest
from posthog.test.base import BaseTest

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from products.data_modeling.backend.facade.contracts import ScheduleOverrun, UnsatisfiableFrequencyError
from products.data_modeling.backend.logic.freshness import (
    STREAMING,
    all_source_floor_bounds,
    all_source_floors,
    compute_effective_cadences,
    validate_declared_target,
)
from products.data_modeling.backend.logic.node_frequency import (
    build_frequency_graph,
    get_declared_anchor,
    get_declared_target,
    get_schedule_overrun,
    latest_schedule_overrun,
    persist_seed_targets,
    resolve_source_intervals,
    saved_query_schedules,
    saved_query_target_bounds,
    seed_targets,
    set_declared_anchor,
    set_declared_pin,
    set_declared_target,
    stage_schedule_overrun,
)
from products.data_modeling.backend.logic.node_suspension import mark_node_suspended
from products.data_modeling.backend.models import DataModelingJob, DataModelingJobEngine, DataModelingJobStatus
from products.data_modeling.backend.models.dag import DAG
from products.data_modeling.backend.models.datawarehouse_managed_viewset import DataWarehouseManagedViewSet
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.edge import Edge
from products.data_modeling.backend.models.node import Node, NodeType
from products.data_modeling.backend.test.helpers import (
    metric_node as _metric_node,
    saved_query_node as _saved_query_node,
    table_node as _table_node,
    warehouse_source_node as _warehouse_source_node,
)
from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind

M15 = timedelta(minutes=15)
M30 = timedelta(minutes=30)
M45 = timedelta(minutes=45)
H1 = timedelta(hours=1)
H6 = timedelta(hours=6)
H12 = timedelta(hours=12)
DAY = timedelta(days=1)


@pytest.mark.django_db
class TestFrequencyTargetAccessors(BaseTest):
    def _node(self) -> Node:
        return _table_node(self.team, DAG.get_or_create_default(self.team), "events", {"origin": "posthog"})

    def test_round_trip(self):
        node = self._node()
        set_declared_target(node, M15)
        node.refresh_from_db()
        self.assertEqual(get_declared_target(node), M15)

    def test_none_clears_the_target(self):
        node = self._node()
        set_declared_target(node, M15)
        set_declared_target(node, None)
        node.refresh_from_db()
        self.assertIsNone(get_declared_target(node))

    def test_setting_target_preserves_sibling_system_state(self):
        node = self._node()
        node.properties = {"system": {"suspended": {"duckdb": True}}}
        node.save(update_fields=["properties"])
        set_declared_target(node, H1)
        node.refresh_from_db()
        self.assertEqual(node.properties["system"]["suspended"], {"duckdb": True})
        self.assertEqual(get_declared_target(node), H1)

    def test_anchor_and_target_share_the_frequency_key_without_clobbering(self):
        node = self._node()
        set_declared_target(node, H1)
        set_declared_anchor(node, 120)
        node.refresh_from_db()
        self.assertEqual(get_declared_target(node), H1)
        self.assertEqual(get_declared_anchor(node), 120)
        set_declared_anchor(node, None)
        node.refresh_from_db()
        self.assertIsNone(get_declared_anchor(node))
        self.assertEqual(get_declared_target(node), H1)

    @parameterized.expand([("negative", -1), ("full_week", 10080)])
    def test_anchor_out_of_range_is_rejected(self, _name, anchor):
        with self.assertRaises(ValueError):
            set_declared_anchor(self._node(), anchor)

    @parameterized.expand([("same_target", M15, True), ("new_target", H1, False)])
    def test_a_schedule_overrun_survives_only_a_save_that_keeps_the_target(
        self, _name: str, saved_target: timedelta, kept: bool
    ) -> None:
        node = self._node()
        set_declared_target(node, M15)
        stage_schedule_overrun(node, ScheduleOverrun(interval=M15, duration=M45, at=timezone.now()))

        set_declared_target(node, saved_target)

        node.refresh_from_db()
        self.assertEqual(get_schedule_overrun(node.properties) is not None, kept)


class TestLatestScheduleOverrun(SimpleTestCase):
    @staticmethod
    def _properties(age: timedelta, duration: timedelta = M45) -> dict:
        node = Node(properties={})
        stage_schedule_overrun(node, ScheduleOverrun(interval=M15, duration=duration, at=timezone.now() - age))
        return node.properties

    @parameterized.expand(
        [
            ("an_hour_old", [timedelta(hours=1)], timedelta(hours=1)),
            ("two_days_old", [timedelta(days=2)], None),
            ("newest_of_several", [timedelta(days=2), timedelta(hours=3), timedelta(hours=1)], timedelta(hours=1)),
            ("long_run_that_ended_in_the_last_day", [timedelta(hours=30)], timedelta(hours=30), timedelta(hours=12)),
        ]
    )
    def test_only_the_newest_overrun_from_the_last_day_is_shown(
        self, _name: str, ages: list[timedelta], expected_age: timedelta | None, duration: timedelta = M45
    ) -> None:
        latest = latest_schedule_overrun(self._properties(age, duration) for age in ages)

        if expected_age is None:
            self.assertIsNone(latest)
        else:
            assert latest is not None
            self.assertAlmostEqual(latest.at, timezone.now() - expected_age, delta=timedelta(minutes=1))


@pytest.mark.django_db
class TestResolveSourceIntervals(BaseTest):
    @property
    def _dag(self) -> DAG:
        return DAG.get_or_create_default(self.team)

    def test_posthog_builtin_is_streaming_unflagged(self):
        node = _table_node(self.team, self._dag, "events", {"origin": "posthog"})
        intervals, best_effort = resolve_source_intervals([node])
        self.assertEqual(intervals, {str(node.id): STREAMING})
        self.assertEqual(best_effort, set())

    def test_unknown_origin_is_streaming_but_flagged(self):
        node = _table_node(self.team, self._dag, "mystery", {})
        intervals, best_effort = resolve_source_intervals([node])
        self.assertEqual(intervals, {str(node.id): STREAMING})
        self.assertEqual(best_effort, {str(node.id)})

    def test_scheduled_import_uses_its_interval(self):
        node = _warehouse_source_node(self.team, self._dag, sync_frequency_interval=H6)
        intervals, best_effort = resolve_source_intervals([node])
        self.assertEqual(intervals, {str(node.id): H6})
        self.assertEqual(best_effort, set())

    @parameterized.expand(
        [
            ("manual_never_synced", None, True),
            ("paused_schema", H6, False),
        ]
    )
    def test_unscheduled_import_is_streaming_but_flagged(self, _name, interval, should_sync):
        node = _warehouse_source_node(self.team, self._dag, sync_frequency_interval=interval, should_sync=should_sync)
        intervals, best_effort = resolve_source_intervals([node])
        self.assertEqual(intervals, {str(node.id): STREAMING})
        self.assertEqual(best_effort, {str(node.id)})


@pytest.mark.django_db
class TestBuildFrequencyGraph(BaseTest):
    def test_endpoint_target_propagates_to_matview_over_streamed_source(self):
        dag = DAG.get_or_create_default(self.team)
        source = _table_node(self.team, dag, "events", {"origin": "posthog"})
        matview = _saved_query_node(self.team, dag, "mv", NodeType.MAT_VIEW)
        endpoint = _saved_query_node(self.team, dag, "ep", NodeType.ENDPOINT)
        Edge.objects.create(team=self.team, dag=dag, source=source, target=matview)
        Edge.objects.create(team=self.team, dag=dag, source=matview, target=endpoint)
        set_declared_target(endpoint, M15)

        graph = build_frequency_graph(dag)
        effective = compute_effective_cadences(
            nodes=graph.nodes, edges=graph.edges, declared_targets=graph.declared_targets
        )

        self.assertEqual(effective[str(matview.id)], M15)
        floor = all_source_floors(graph.edges, graph.source_intervals).get(str(matview.id), STREAMING)
        self.assertEqual(floor, STREAMING)

    @parameterized.expand([("user_reader", False, H12, H12), ("managed_reader", True, M15, STREAMING)])
    def test_only_a_managed_reader_pulls_a_managed_view_to_its_cadence(
        self, _name, reader_is_managed, expected, reader_floor
    ):
        dag = DAG.get_or_create_default(self.team)
        viewset = DataWarehouseManagedViewSet.objects.create(
            team=self.team, kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS
        )
        managed_view = _saved_query_node(self.team, dag, "revenue_view", NodeType.MAT_VIEW)
        reader = _saved_query_node(self.team, dag, "reader", NodeType.ENDPOINT)
        for node in [managed_view, reader] if reader_is_managed else [managed_view]:
            assert node.saved_query is not None
            node.saved_query.managed_viewset = viewset
            node.saved_query.save(update_fields=["managed_viewset"])
        Edge.objects.create(team=self.team, dag=dag, source=managed_view, target=reader)
        set_declared_target(managed_view, H12)
        set_declared_target(reader, M15)

        graph = build_frequency_graph(dag)
        effective = compute_effective_cadences(
            nodes=graph.nodes, edges=graph.edges, declared_targets=graph.declared_targets
        )

        self.assertEqual(effective[str(managed_view.id)], expected)
        floors = all_source_floor_bounds(graph.edges, graph.source_intervals)
        self.assertEqual(floors[str(reader.id)].value, reader_floor)

    @parameterized.expand(
        [
            # (source interval, None for streaming), [(managed node type, declared target)], floor, blocker index
            ("declared_finer_than_source", H6, [(NodeType.MAT_VIEW, M15)], H6, 1),
            ("unscheduled_materialized_view", H6, [(NodeType.MAT_VIEW, None)], H6, 0),
            ("materialized_view", None, [(NodeType.MAT_VIEW, H12)], H12, 1),
            (
                "query_time_view_over_a_materialized_view",
                None,
                [(NodeType.MAT_VIEW, H12), (NodeType.VIEW, None)],
                H12,
                1,
            ),
            ("query_time_view_with_a_declared_cadence", None, [(NodeType.VIEW, H12)], None, None),
        ]
    )
    def test_a_user_reader_cannot_be_fresher_than_a_managed_views_data(
        self, _name, source_interval, managed_chain, expected_floor, blocker_index
    ):
        dag = DAG.get_or_create_default(self.team)
        viewset = DataWarehouseManagedViewSet.objects.create(
            team=self.team, kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS
        )
        chain = [
            _warehouse_source_node(self.team, dag, sync_frequency_interval=source_interval)
            if source_interval
            else _table_node(self.team, dag, "events", {"origin": "posthog"})
        ]
        for index, (node_type, target) in enumerate(managed_chain):
            managed_view = _saved_query_node(self.team, dag, f"managed_view_{index}", node_type)
            assert managed_view.saved_query is not None
            managed_view.saved_query.managed_viewset = viewset
            managed_view.saved_query.save(update_fields=["managed_viewset"])
            set_declared_target(managed_view, target)
            chain.append(managed_view)
        reader = _saved_query_node(self.team, dag, "reader", NodeType.MAT_VIEW)
        chain.append(reader)
        for upstream, downstream in itertools.pairwise(chain):
            Edge.objects.create(team=self.team, dag=dag, source=upstream, target=downstream)

        assert reader.saved_query_id is not None
        resolved = saved_query_target_bounds(self.team.id, reader.saved_query_id)

        assert resolved is not None
        floor = resolved.bounds.floor
        expected = None if expected_floor is None else (expected_floor, str(chain[blocker_index].id))
        self.assertEqual((floor.value, floor.blocker) if floor else None, expected)

    @parameterized.expand(
        [
            ("a_pinned_upstream_view_sets_it", None, True, True),
            ("a_slow_source_sets_it", H6, False, False),
        ]
    )
    def test_floor_pinned_tells_a_pinned_view_from_a_slow_source(self, _name, source_interval, pin_upstream, expected):
        dag = DAG.get_or_create_default(self.team)
        source = (
            _warehouse_source_node(self.team, dag, sync_frequency_interval=source_interval)
            if source_interval
            else _table_node(self.team, dag, "events", {"origin": "posthog"})
        )
        upstream = _saved_query_node(self.team, dag, "upstream", NodeType.MAT_VIEW)
        reader = _saved_query_node(self.team, dag, "reader", NodeType.MAT_VIEW)
        for parent, child in itertools.pairwise([source, upstream, reader]):
            Edge.objects.create(team=self.team, dag=dag, source=parent, target=child)
        if pin_upstream:
            set_declared_target(upstream, H6)
            set_declared_pin(upstream, True)

        assert reader.saved_query_id is not None
        resolved = saved_query_target_bounds(self.team.id, reader.saved_query_id)

        assert resolved is not None and resolved.bounds.floor is not None
        self.assertEqual((resolved.bounds.floor.value, resolved.floor_pinned), (H6, expected))

    def test_imported_source_floor_makes_a_tighter_descendant_unsatisfiable(self):
        dag = DAG.get_or_create_default(self.team)
        source = _warehouse_source_node(self.team, dag, sync_frequency_interval=H6)
        matview = _saved_query_node(self.team, dag, "mv", NodeType.MAT_VIEW)
        Edge.objects.create(team=self.team, dag=dag, source=source, target=matview)

        graph = build_frequency_graph(dag)
        floor = all_source_floors(graph.edges, graph.source_intervals).get(str(matview.id), STREAMING)
        self.assertEqual(floor, H6)
        with self.assertRaises(UnsatisfiableFrequencyError):
            validate_declared_target(
                node_id=str(matview.id),
                target=M15,
                edges=graph.edges,
                declared_targets=graph.declared_targets,
                source_intervals=graph.source_intervals,
            )


@pytest.mark.django_db
class TestSeedTargets(BaseTest):
    def _view_node_in_dag_with(self, *, saved_query_interval=None, dag_interval) -> tuple[DAG, Node]:
        dag = DAG.objects.create(team=self.team, name="seed-demo", sync_frequency_interval=dag_interval)
        saved_query = DataWarehouseSavedQuery.objects.create(
            name="v",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
            sync_frequency_interval=saved_query_interval,
        )
        node = Node.objects.create(team=self.team, dag=dag, saved_query=saved_query, type=NodeType.VIEW)
        return dag, node

    @parameterized.expand(
        [
            ("legacy_saved_query_interval_wins", H1, DAY, H1),
            ("falls_back_to_dag_interval", None, DAY, DAY),
            ("no_signal_leaves_node_unseeded", None, None, None),
        ]
    )
    def test_seed(self, _name, saved_query_interval, dag_interval, expected):
        dag, node = self._view_node_in_dag_with(saved_query_interval=saved_query_interval, dag_interval=dag_interval)
        seeds = seed_targets(dag)
        self.assertEqual(seeds, {} if expected is None else {str(node.id): expected})

    @parameterized.expand(
        [
            ("source_table", lambda team, dag: _table_node(team, dag, "events", {"origin": "posthog"})),
            ("metric", lambda team, dag: _metric_node(team, dag, "weekly_active_accounts")),
        ]
    )
    def test_nodes_that_never_run_are_never_seeded(self, _name, make_node):
        dag = DAG.objects.create(team=self.team, name=f"seed-demo-{_name}", sync_frequency_interval=H1)
        make_node(self.team, dag)
        self.assertEqual(seed_targets(dag), {})
        self.assertEqual(persist_seed_targets(dag), 0)


@pytest.mark.django_db
class TestPersistSeedTargets(BaseTest):
    def test_clamps_seed_finer_than_source_before_persisting(self):
        # a node's v1 cadence (15min via the DAG) is finer than its 6h source: the backfill must
        # persist the clamped 6h target the scheduler will actually run, not the raw 15min seed
        dag = DAG.objects.create(team=self.team, name="backfill-clamp", sync_frequency_interval=M15)
        source = _warehouse_source_node(self.team, dag, sync_frequency_interval=H6)
        matview = _saved_query_node(self.team, dag, "mv", NodeType.MAT_VIEW)
        Edge.objects.create(team=self.team, dag=dag, source=source, target=matview)

        self.assertEqual(persist_seed_targets(dag), 1)
        matview.refresh_from_db()
        self.assertEqual(get_declared_target(matview), H6)

    def test_snaps_non_bucket_seed_down_to_a_finer_bucket(self):
        # a 45min v1 cadence over a streamed source isn't schedulable; persist the nearest finer
        # bucket (30min) so declared == effective and reconcile never sees a non-bucket target
        dag = DAG.objects.create(team=self.team, name="backfill-snap", sync_frequency_interval=M45)
        source = _table_node(self.team, dag, "events", {"origin": "posthog"})
        matview = _saved_query_node(self.team, dag, "mv", NodeType.MAT_VIEW)
        Edge.objects.create(team=self.team, dag=dag, source=source, target=matview)

        self.assertEqual(persist_seed_targets(dag), 1)
        matview.refresh_from_db()
        self.assertEqual(get_declared_target(matview), M30)


@pytest.mark.django_db
class TestSavedQuerySchedules(BaseTest):
    def _saved_query(self, name: str = "mv", *, is_materialized: bool = True) -> DataWarehouseSavedQuery:
        return DataWarehouseSavedQuery.objects.create(
            name=name,
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
            is_materialized=is_materialized,
        )

    def _materialized_query(self, dag: DAG, target: timedelta, name: str = "mv") -> DataWarehouseSavedQuery:
        saved_query = self._saved_query(name)
        node = Node.objects.create(team=self.team, dag=dag, saved_query=saved_query, type=NodeType.MAT_VIEW)
        set_declared_target(node, target)
        return saved_query

    def _complete_run(self, saved_query: DataWarehouseSavedQuery, finished_at: datetime) -> None:
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJobStatus.COMPLETED,
            engine=DataModelingJobEngine.CLICKHOUSE,
            last_run_at=finished_at,
        )

    def test_next_run_is_the_last_materialization_plus_the_scheduled_cadence(self):
        dag = DAG.objects.create(team=self.team, name="schedules")
        saved_query = self._materialized_query(dag, H6)
        finished_at = timezone.now() - H1
        self._complete_run(saved_query, finished_at)

        schedule = saved_query_schedules(self.team.id, [saved_query])[str(saved_query.id)]

        self.assertEqual(schedule.interval, H6)
        self.assertEqual(schedule.next_run_at, finished_at + H6)

    def test_next_run_is_unknown_before_the_first_materialization(self):
        dag = DAG.objects.create(team=self.team, name="schedules")
        saved_query = self._materialized_query(dag, H6)

        schedule = saved_query_schedules(self.team.id, [saved_query])[str(saved_query.id)]

        self.assertEqual(schedule.interval, H6)
        self.assertIsNone(schedule.next_run_at)

    def test_unmaterialized_and_nodeless_queries_have_no_schedule(self):
        dag = DAG.objects.create(team=self.team, name="schedules")
        unmaterialized = self._saved_query("draft", is_materialized=False)
        set_declared_target(
            Node.objects.create(team=self.team, dag=dag, saved_query=unmaterialized, type=NodeType.VIEW), H6
        )
        nodeless = self._saved_query("nodeless")

        self.assertEqual(saved_query_schedules(self.team.id, [unmaterialized, nodeless]), {})

    def test_each_query_gets_its_own_last_materialization(self):
        dag = DAG.objects.create(team=self.team, name="schedules")
        first = self._materialized_query(dag, H6, "first")
        second = self._materialized_query(dag, H6, "second")
        never_ran = self._materialized_query(dag, H6, "never_ran")
        first_finished = timezone.now() - H1
        second_finished = timezone.now() - H12
        self._complete_run(first, first_finished - H1)
        self._complete_run(first, first_finished)
        self._complete_run(second, second_finished)

        schedules = saved_query_schedules(self.team.id, [first, second, never_ran])

        self.assertEqual(schedules[str(first.id)].next_run_at, first_finished + H6)
        self.assertEqual(schedules[str(second.id)].next_run_at, second_finished + H6)
        self.assertIsNone(schedules[str(never_ran.id)].next_run_at)

    def test_a_query_suspended_for_clickhouse_has_no_schedule(self):
        # The scheduler skips a suspended node, so a next run derived from its old success would never happen.
        dag = DAG.objects.create(team=self.team, name="schedules")
        saved_query = self._materialized_query(dag, H6)
        self._complete_run(saved_query, timezone.now() - H1)
        node = Node.objects.get(team=self.team, saved_query=saved_query)
        mark_node_suspended(node, engine=DataModelingJobEngine.CLICKHOUSE, reason="repeated failures", job_id="job-1")
        node.save(update_fields=["properties"])

        self.assertEqual(saved_query_schedules(self.team.id, [saved_query]), {})
