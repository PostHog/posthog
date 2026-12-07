from datetime import UTC, date, datetime
from typing import Any

import pytest
import time_machine

from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network
from products.warehouse_sources.sources.shapelessai._config import ShapelessAISourceConfig
from products.warehouse_sources.sources.shapelessai.shapelessai import ShapelessAIResumeConfig, validate_credentials
from products.warehouse_sources.sources.shapelessai.source import ShapelessAISource

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _driver() -> SourceDriver:
    return SourceDriver(ShapelessAISource(), ShapelessAISourceConfig(api_key="slk_test"))


def _posts(*ids: str) -> ScriptedResponse:
    return ScriptedResponse(json={"posts": [{"id": post_id} for post_id in ids]})


class TestShapelessAIJobs:
    def test_jobs_follow_next_cursor_as_before_and_save_it_before_each_next_page(self) -> None:
        result = _driver().run(
            "jobs",
            [
                ScriptedResponse(json={"jobs": [{"id": "a"}], "nextCursor": "2026-11-15T14:30:12.010Z~a"}),
                ScriptedResponse(json={"jobs": [{"id": "b"}], "nextCursor": "2026-11-01T09:00:00.000Z~b"}),
                ScriptedResponse(json={"jobs": [{"id": "c"}], "nextCursor": None}),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/api/v1/jobs"] * 3
        assert result.params("before") == [None, "2026-11-15T14:30:12.010Z~a", "2026-11-01T09:00:00.000Z~b"]
        assert [row["id"] for row in result.rows] == ["a", "b", "c"]
        assert result.saved_states == [
            ShapelessAIResumeConfig(paginator_state={"cursor": "2026-11-15T14:30:12.010Z~a"}),
            ShapelessAIResumeConfig(paginator_state={"cursor": "2026-11-01T09:00:00.000Z~b"}),
        ]

    def test_a_body_without_the_row_key_fails_instead_of_syncing_nothing(self) -> None:
        result = _driver().run("tags", [ScriptedResponse(json={"error": "unexpected"})])

        assert result.raised is not None
        assert result.rows == []

    def test_a_revoked_key_fails_with_the_text_the_non_retryable_map_matches(self) -> None:
        result = _driver().run("connections", always(ScriptedResponse(status=401, json={"error": "Unauthorized"})))

        assert result.raised is not None
        assert "401 Client Error: Unauthorized" in str(result.raised)


class TestShapelessAIPosts:
    def test_posts_walk_contiguous_spans_from_the_origin_to_a_year_after_now(self) -> None:
        with time_machine.travel(NOW, tick=False):
            result = _driver().run("posts", [_posts("a"), _posts(), _posts("b"), _posts("c")])

        assert result.raised is None
        assert list(zip(result.params("from"), result.params("to"))) == [
            ("2024-01-01T00:00:00.000Z", "2024-12-30T23:59:59.999Z"),
            ("2024-12-31T00:00:00.000Z", "2025-12-30T23:59:59.999Z"),
            ("2025-12-31T00:00:00.000Z", "2026-12-30T23:59:59.999Z"),
            ("2026-12-31T00:00:00.000Z", "2027-12-03T11:59:59.999Z"),
        ]
        assert [row["id"] for row in result.rows] == ["a", "b", "c"]
        assert result.saved_states == [
            ShapelessAIResumeConfig(paginator_state={"window_start": "2024-12-31T00:00:00.000Z"}),
            ShapelessAIResumeConfig(paginator_state={"window_start": "2025-12-31T00:00:00.000Z"}),
            ShapelessAIResumeConfig(paginator_state={"window_start": "2026-12-31T00:00:00.000Z"}),
        ]

    def test_resume_starts_at_the_saved_span(self) -> None:
        with time_machine.travel(NOW, tick=False):
            result = _driver().run(
                "posts",
                [_posts("b"), _posts("c")],
                resume_state=ShapelessAIResumeConfig(paginator_state={"window_start": "2025-12-31T00:00:00.000Z"}),
            )

        assert result.raised is None
        assert result.params("from") == ["2025-12-31T00:00:00.000Z", "2026-12-31T00:00:00.000Z"]
        assert [row["id"] for row in result.rows] == ["b", "c"]


class TestShapelessAIMetrics:
    @pytest.mark.parametrize(
        "endpoint,should_use_incremental_field,last_value,expected_days",
        [
            ("daily_metrics", False, None, "365"),
            ("daily_metrics", True, None, "365"),
            # A week of lookback before the cursor, today included.
            ("daily_metrics", True, date(2026, 12, 1), "10"),
            ("daily_metrics", True, "2026-12-03", "8"),
            ("daily_metrics", True, date(2024, 6, 1), "365"),
            # Per-connection rows are a full refresh of the widest window.
            ("connection_metrics", False, None, "365"),
        ],
    )
    def test_days_covers_the_range_the_read_needs(
        self, endpoint: str, should_use_incremental_field: bool, last_value: Any, expected_days: str
    ) -> None:
        key = "days" if endpoint == "daily_metrics" else "connections"
        row = {"date": "2026-12-03", "connectionId": "c1"}
        with time_machine.travel(NOW, tick=False):
            result = _driver().run(
                endpoint,
                [ScriptedResponse(json={"window": {}, "totals": {}, key: [row], "unattributed": None})],
                incremental_field="date",
                should_use_incremental_field=should_use_incremental_field,
                db_incremental_field_last_value=last_value,
            )

        assert result.raised is None
        assert result.paths == ["/api/metrics/daily"]
        assert result.params("days") == [expected_days]
        assert result.rows == [row]


class TestShapelessAIValidateCredentials:
    @pytest.mark.parametrize(
        "status,expected",
        [
            (200, (True, None)),
            (
                401,
                (
                    False,
                    "ShapelessAI didn't accept this API key. Create a new key under Settings, API keys in ShapelessAI.",
                ),
            ),
            (403, (False, "This ShapelessAI API key has no `read` scope. Create a key with the `read` scope.")),
            (
                503,
                (False, "The ShapelessAI API returned an unexpected status code (503). Try again in a few minutes."),
            ),
        ],
    )
    def test_maps_the_me_response_to_a_message(self, status: int, expected: tuple[bool, str | None]) -> None:
        answer = ScriptedResponse(status=status, json={"accountId": "acc_1"} if status == 200 else {"error": "no"})
        # The tracked session retries a 5xx, so a server error answers every attempt.
        with scripted_network(always(answer) if status >= 500 else [answer]) as network:
            assert validate_credentials("slk_test") == expected

        request = network.requests_log[0]
        assert request.url == "https://shapelessai.com/api/me"
        assert request.headers["authorization"] == "Bearer slk_test"
