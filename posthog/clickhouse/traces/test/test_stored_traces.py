import base64
from uuid import UUID

from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from parameterized import parameterized

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.traces.stored_traces import find_stored_trace_ids

A_HEX = (1).to_bytes(16, "big").hex()
B_HEX = (2).to_bytes(16, "big").hex()
C_HEX = (3).to_bytes(16, "big").hex()


class TestFindStoredTraceIds(ClickhouseTestMixin, APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = True

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        rows = [
            f"('019e8760-0000-0000-0000-{n:012d}', {cls.team.id}, "
            f"'{base64.b64encode(bytes.fromhex(trace_hex)).decode()}', "
            f"'{base64.b64encode(n.to_bytes(8, 'big')).decode()}', '', 'op', 2, "
            "'2026-06-02 08:00:00', '2026-06-02 08:00:01', '2026-06-02 08:00:00', 0, 'web')"
            for n, trace_hex in enumerate([A_HEX, B_HEX], start=1)
        ]
        sync_execute(
            "INSERT INTO trace_spans (uuid, team_id, trace_id, span_id, parent_span_id, name, kind, "
            "timestamp, end_time, observed_timestamp, status_code, service_name) VALUES " + ",".join(rows)
        )

    def test_find_stored_trace_ids_returns_the_hex_ids_that_hold_spans(self):
        found = find_stored_trace_ids(self.team, [A_HEX, str(UUID(B_HEX)), C_HEX, "not-an-id", "0" * 32])
        self.assertEqual(found, frozenset({A_HEX, B_HEX}))

    @parameterized.expand([("empty", []), ("unparseable", ["not-an-id"])])
    def test_find_stored_trace_ids_makes_no_query_for_no_usable_id(self, _name: str, trace_ids: list[str]):
        with patch("posthog.clickhouse.traces.stored_traces.execute_hogql_query") as execute:
            self.assertEqual(find_stored_trace_ids(self.team, trace_ids), frozenset())
        execute.assert_not_called()
