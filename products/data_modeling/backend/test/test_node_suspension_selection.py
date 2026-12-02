import datetime as dt
from uuid import uuid4

from posthog.test.base import BaseTest

from django.test import SimpleTestCase

from parameterized import parameterized

from products.data_modeling.backend.logic.node_suspension_selection import Selection, matching_suspension_markers
from products.data_modeling.backend.logic.saved_query_dag_sync import sync_saved_query_to_dag
from products.data_modeling.backend.models.data_modeling_job import DataModelingJobEngine
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.node import Node

CLICKHOUSE = DataModelingJobEngine.CLICKHOUSE
TRINO = DataModelingJobEngine.MANAGED_WAREHOUSE
OVERFLOW = "Code: 407. DB::Exception: Can't compare decimal number due to overflow. (DECIMAL_OVERFLOW)"
CUSTOMER_ERROR = "Code: 47. DB::Exception: Unknown expression identifier 'foo'"
INCIDENT = "2026-09-30T00:30:00+00:00"
WINDOW_START = dt.datetime(2026, 9, 29, tzinfo=dt.UTC)
WINDOW_END = dt.datetime(2026, 10, 1, tzinfo=dt.UTC)


class TestSelectionMatches(SimpleTestCase):
    @parameterized.expand(
        [
            ("same_engine_and_reason", CLICKHOUSE, OVERFLOW, INCIDENT, True),
            ("other_engine", TRINO, OVERFLOW, INCIDENT, False),
            ("other_reason", CLICKHOUSE, CUSTOMER_ERROR, INCIDENT, False),
            ("before_the_window", CLICKHOUSE, OVERFLOW, "2026-09-28T23:59:00+00:00", False),
            ("at_the_window_end", CLICKHOUSE, OVERFLOW, "2026-10-01T00:00:00+00:00", False),
            ("unreadable_time", CLICKHOUSE, OVERFLOW, "", False),
        ]
    )
    def test_matches_only_markers_inside_the_selection(
        self, _name: str, engine: str, reason: str, at: str, expected: bool
    ) -> None:
        selection = Selection(
            engine=CLICKHOUSE,
            reason_contains=("DECIMAL_OVERFLOW",),
            suspended_from=WINDOW_START,
            suspended_to=WINDOW_END,
        )

        assert selection.matches(engine, {"reason": reason, "at": at}) is expected


class TestMatchingSuspensionMarkers(BaseTest):
    def _node(self, markers: dict[str, str]) -> Node:
        saved_query = DataWarehouseSavedQuery.objects.create(
            name=f"model_{uuid4().hex[:8]}",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
        )
        node = sync_saved_query_to_dag(saved_query)
        assert node is not None
        node.properties = {
            **(node.properties or {}),
            "system": {"suspended": {engine: {"at": INCIDENT, "reason": reason} for engine, reason in markers.items()}},
        }
        node.save()
        return node

    def test_selects_by_saved_query_across_engines(self) -> None:
        node = self._node({CLICKHOUSE: OVERFLOW, TRINO: CUSTOMER_ERROR})
        self._node({CLICKHOUSE: OVERFLOW})
        assert node.saved_query_id is not None
        no_filter = Selection(engine=None, reason_contains=(), suspended_from=None, suspended_to=None)

        markers = matching_suspension_markers(
            team_id=self.team.pk, node_ids=None, saved_query_ids=[node.saved_query_id], selection=no_filter
        )

        assert sorted((marker.node.pk, marker.engine) for marker in markers) == sorted(
            [(node.pk, CLICKHOUSE), (node.pk, TRINO)]
        )
