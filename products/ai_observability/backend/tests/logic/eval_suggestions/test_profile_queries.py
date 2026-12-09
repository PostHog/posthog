import uuid
from datetime import timedelta
from typing import Any

from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event

from django.utils import timezone

from posthog.models.ai_events.test_util import bulk_create_ai_events

from products.ai_observability.backend.logic.eval_suggestions.profile_queries import (
    ErrorPrefixRow,
    ProfileWindow,
    SegmentValueRow,
    ToolCallsRow,
    TrafficCounts,
    load_daily_traffic,
    load_error_prefixes,
    load_segment_values,
    load_tool_calls,
    load_traffic_counts,
)


class TestProfileQueries(ClickhouseTestMixin, BaseTest):
    def _generation(
        self, trace_id: str | None, hours_ago: float, properties: dict[str, Any], ai_events_copies: int = 1
    ) -> None:
        event_uuid = str(uuid.uuid4())
        timestamp = self.end - timedelta(hours=hours_ago)
        properties = {"$ai_model": "example-model-mini", **properties}
        if trace_id is not None:
            properties["$ai_trace_id"] = trace_id
        _create_event(
            team=self.team,
            event="$ai_generation",
            distinct_id="user-1",
            timestamp=timestamp,
            properties=properties,
            event_uuid=event_uuid,
        )
        bulk_create_ai_events(
            [
                {
                    "event": "$ai_generation",
                    "event_uuid": event_uuid,
                    "distinct_id": "user-1",
                    "team_id": self.team.pk,
                    # Copies with the same sort key collapse on insert, so each copy is a second later.
                    "timestamp": timestamp + timedelta(seconds=copy),
                    "properties": properties,
                }
                for copy in range(ai_events_copies)
            ]
        )

    def test_the_profile_reads_traffic_tools_errors_and_segments(self) -> None:
        self.end = timezone.now() - timedelta(minutes=30)
        for index, product in enumerate(["chat-1", "chat-2", "search"]):
            self._generation(
                f"trace-{index}",
                3 + index / 60,
                {"ai_product": product, "$ai_tools_called": "search, fetch", "$ai_session_id": "s1"},
                ai_events_copies=2 if product == "chat-1" else 1,
            )
        self._generation(
            "failed", 48, {"ai_product": "search", "$ai_is_error": True, "$ai_error": "RateLimitError: slow down"}
        )
        self._generation(None, 5, {"ai_product": "search"})
        window = ProfileWindow(start=self.end - timedelta(days=7), end=self.end)

        assert load_traffic_counts(self.team, window) == TrafficCounts(generations=5, sessions=1, session_traces=3)
        daily = sorted(load_daily_traffic(self.team, window, 1000), key=lambda row: row.days_ago)
        assert [(r.days_ago, r.generations, r.traces, r.with_tools, r.with_session) for r in daily] == [
            (0, 3, 3, 3, 3),
            (2, 1, 1, 0, 0),
        ]
        assert daily[0].models == ("example-model-mini",)
        assert sorted(load_tool_calls(self.team, window, 1000), key=lambda row: row.tool) == [
            ToolCallsRow(tool="fetch", calls=3),
            ToolCallsRow(tool="search", calls=3),
        ]
        assert load_error_prefixes(self.team, window) == [ErrorPrefixRow(prefix="RateLimitError: slow down", errors=1)]
        assert sorted(load_segment_values(self.team, window, 1000), key=lambda row: row.value) == [
            SegmentValueRow(key="ai_product", value="chat", generations=2),
            SegmentValueRow(key="ai_product", value="search", generations=2),
        ]
