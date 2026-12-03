from typing import TYPE_CHECKING

from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from .trace_fixtures import GENERATION, T0, create_trace, encode_segment

if TYPE_CHECKING:
    from rest_framework.response import _MonkeyPatchedResponse


FIND_STORED_TRACE_IDS = "products.ai_observability.backend.logic.traces.distributed_trace_queries.find_stored_trace_ids"
DISTRIBUTED_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN = "00f067aa0ba902b7"


class TestTraceDistributedTracesView(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        create_trace(self.team, extra_properties={"$trace_id": DISTRIBUTED_TRACE, "$span_id": SPAN})

    def _get(
        self, segment: str = encode_segment("trace-1"), *, headers: dict[str, str] | None = None
    ) -> tuple["_MonkeyPatchedResponse", MagicMock]:
        with patch(FIND_STORED_TRACE_IDS, return_value=frozenset({DISTRIBUTED_TRACE})) as find_stored:
            response = self.client.get(
                f"/api/projects/{self.team.id}/ai_observability/traces/{segment}/distributed_traces/",
                {"timestamp_hint": T0.isoformat()},
                headers=headers or {},
            )
        return response, find_stored

    def test_returns_links_in_camel_case(self) -> None:
        response, _find_stored = self._get()

        assert (response.status_code, response.json()) == (
            200,
            {
                "trace": {"traceId": DISTRIBUTED_TRACE},
                "steps": [{"nodeId": GENERATION, "traceId": DISTRIBUTED_TRACE, "spanId": SPAN}],
            },
        )

    @parameterized.expand(
        [
            (["llm_analytics:read"], 403),
            (["tracing:read"], 403),
            (["llm_analytics:read", "tracing:read"], 200),
        ]
    )
    def test_an_api_key_needs_both_scopes(self, scopes: list[str], expected_status: int) -> None:
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response, _find_stored = self._get(headers={"authorization": f"Bearer {key}"})

        assert response.status_code == expected_status, response.content

    def test_rejects_an_unencoded_trace_id(self) -> None:
        response, find_stored = self._get("trace-1")

        assert (response.status_code, find_stored.called) == (400, False)
