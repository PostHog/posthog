from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
import time_machine

from products.warehouse_sources.sources.perform_media._config import PerformMediaSourceConfig
from products.warehouse_sources.sources.perform_media.perform_media import (
    PerformMediaResumeConfig,
    validate_credentials,
)
from products.warehouse_sources.sources.perform_media.settings import PAGE_SIZE
from products.warehouse_sources.sources.perform_media.source import PerformMediaSource
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
)

# 05:00 UTC, so the latest day every time zone has reached is the 14th.
NOW = datetime(2026, 10, 15, 5, tzinfo=UTC)
EMPTY = ScriptedResponse(json={"metadata": {"rowCount": 0}, "data": []})


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with time_machine.travel(NOW, tick=False):
        yield


def _rows(count: int, start: int = 0) -> list[dict[str, Any]]:
    return [
        {"campaign_id": start + i, "campaign_name": f"Campaign {start + i}", "impressions": 1} for i in range(count)
    ]


def _by_day_and_page(pages: dict[tuple[str, int], ScriptedResponse]) -> Callable[[RecordedRequest], ScriptedResponse]:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        body = request.json()
        assert body["dateFilter"]["start"] == body["dateFilter"]["end"]
        return pages.get((body["dateFilter"]["start"], body["paging"]["pageNumber"]), EMPTY)

    return respond


def _run(script: Any, endpoint: str = "campaign_report_daily", **inputs: Any) -> DriveResult:
    return SourceDriver(PerformMediaSource(), PerformMediaSourceConfig(access_token="pm_token")).run(
        endpoint, script, **inputs
    )


def _days_and_pages(result: DriveResult) -> list[tuple[str, int]]:
    return [(r.json()["dateFilter"]["start"], r.json()["paging"]["pageNumber"]) for r in result.requests]


class TestReports:
    @pytest.mark.parametrize(
        ("endpoint", "dimensions"),
        [
            ("campaign_report_daily", ["date", "campaignId", "campaign"]),
            ("ad_group_report_daily", ["date", "campaignId", "campaign", "adGroupId", "adGroup"]),
            ("ad_report_daily", ["date", "campaignId", "campaign", "adGroupId", "adGroup", "adId"]),
            (
                "keyword_report_daily",
                ["date", "campaignId", "campaign", "adGroupId", "adGroup", "matchedTerm", "keywordMatchType"],
            ),
        ],
    )
    def test_posts_one_report_request_per_day_with_the_level_dimensions(
        self, endpoint: str, dimensions: list[str]
    ) -> None:
        result = _run(
            always(EMPTY), endpoint, incremental_field="date", db_incremental_field_last_value=date(2026, 10, 13)
        )

        assert result.raised is None
        assert [r.method for r in result.requests] == ["POST", "POST"]
        assert {r.path for r in result.requests} == {"/reportservice/api/v1/reports"}
        assert {r.headers["authorization"] for r in result.requests} == {"Bearer pm_token"}
        body = result.requests[0].json()
        assert [d["field"] for d in body["dimensions"]] == dimensions
        assert [m["field"] for m in body["measures"]] == [
            "impressions",
            "clicks",
            "ctr",
            "cost",
            "conversions",
            "conversionRate",
            "conversionValue",
            "cpc",
            "cpm",
            "cpa",
            "valuePerConversion",
        ]
        assert body["paging"] == {"pageNumber": 1, "pageSize": PAGE_SIZE}
        assert _days_and_pages(result) == [("2026-10-13", 1), ("2026-10-14", 1)]

    def test_walks_pages_until_a_short_page_and_stamps_each_row_with_its_day(self) -> None:
        result = _run(
            _by_day_and_page(
                {
                    ("2026-10-13", 1): ScriptedResponse(json={"data": _rows(PAGE_SIZE)}),
                    ("2026-10-13", 2): ScriptedResponse(json={"data": _rows(2, start=PAGE_SIZE)}),
                    ("2026-10-14", 1): ScriptedResponse(json={"data": _rows(1)}),
                }
            ),
            incremental_field="date",
            db_incremental_field_last_value=date(2026, 10, 13),
        )

        assert result.raised is None
        assert _days_and_pages(result) == [("2026-10-13", 1), ("2026-10-13", 2), ("2026-10-14", 1)]
        assert len(result.rows) == PAGE_SIZE + 3
        assert {row["date"] for row in result.rows[: PAGE_SIZE + 2]} == {date(2026, 10, 13)}
        assert result.rows[-1]["date"] == date(2026, 10, 14)
        assert result.saved_states == [
            PerformMediaResumeConfig(next_day="2026-10-13", next_page=2),
            PerformMediaResumeConfig(next_day="2026-10-14"),
        ]

    @pytest.mark.parametrize(
        ("row_count", "expected_requests"),
        [
            (PAGE_SIZE, [("2026-10-14", 1)]),
            (PAGE_SIZE + 1, [("2026-10-14", 1), ("2026-10-14", 2)]),
        ],
    )
    def test_a_full_page_stops_once_row_count_rows_are_read(
        self, row_count: int, expected_requests: list[tuple[str, int]]
    ) -> None:
        result = _run(
            _by_day_and_page(
                {
                    ("2026-10-14", 1): ScriptedResponse(
                        json={"metadata": {"rowCount": row_count}, "data": _rows(PAGE_SIZE)}
                    ),
                    ("2026-10-14", 2): ScriptedResponse(
                        json={"metadata": {"rowCount": row_count}, "data": _rows(1, start=PAGE_SIZE)}
                    ),
                }
            ),
            incremental_field="date",
            db_incremental_field_last_value=date(2026, 10, 14),
        )

        assert result.raised is None
        assert _days_and_pages(result) == expected_requests

    @pytest.mark.parametrize(
        ("inputs", "resume_state", "expected_first"),
        [
            # No cursor and no recorded history start: the last 363 days.
            ({}, None, ("2025-10-16", 1)),
            ({"history_start": datetime(2026, 4, 1, tzinfo=UTC)}, None, ("2026-04-01", 1)),
            # The watermark arrives already shifted back by the schema's lookback.
            (
                {
                    "incremental_field": "date",
                    "db_incremental_field_last_value": date(2026, 9, 30),
                    "history_start": datetime(2026, 4, 1, tzinfo=UTC),
                },
                None,
                ("2026-09-30", 1),
            ),
            # A cursor or a history start past the API's 365-day limit is held to the limit.
            ({"history_start": datetime(2025, 1, 1, tzinfo=UTC)}, None, ("2025-10-16", 1)),
            (
                {"incremental_field": "date", "db_incremental_field_last_value": date(2024, 6, 1)},
                None,
                ("2025-10-16", 1),
            ),
            ({}, PerformMediaResumeConfig(next_day="2026-10-14", next_page=3), ("2026-10-14", 3)),
            ({}, PerformMediaResumeConfig(next_day="2025-01-01", next_page=3), ("2025-10-16", 1)),
        ],
    )
    def test_starts_at_the_saved_page_the_watermark_or_the_history_start(
        self,
        inputs: dict[str, Any],
        resume_state: PerformMediaResumeConfig | None,
        expected_first: tuple[str, int],
    ) -> None:
        result = _run(always(EMPTY), resume_state=resume_state, **inputs)

        assert result.raised is None
        requests = _days_and_pages(result)
        assert requests[0] == expected_first
        assert requests[-1][0] == "2026-10-14"

    def test_a_body_without_the_data_list_fails_instead_of_syncing_nothing(self) -> None:
        result = _run(
            always(ScriptedResponse(json={"records": _rows(1)})),
            incremental_field="date",
            db_incremental_field_last_value=date(2026, 10, 14),
        )

        assert result.raised is not None
        assert result.rows == []


class TestErrors:
    @pytest.mark.parametrize("status", [400, 401, 403])
    def test_a_rejected_request_fails_with_a_non_retryable_message(self, status: int) -> None:
        result = _run(
            always(ScriptedResponse(status=status, json={"errors": [{"code": "DIMENSION_INVALID"}]})),
            incremental_field="date",
            db_incremental_field_last_value=date(2026, 10, 14),
        )

        assert result.raised is not None
        assert any(key in str(result.raised) for key in PerformMediaSource().get_non_retryable_errors())
        assert "pm_token" not in str(result.raised)

    @pytest.mark.parametrize(
        ("answer", "expected_valid", "message_fragment"),
        [
            (EMPTY, True, None),
            (ScriptedResponse(status=401, json={}), False, "rejected the access token"),
            (ScriptedResponse(status=403, json={}), False, "rejected the access token"),
            (ScriptedResponse(status=400, json={}), False, "rejected the test report request"),
            (ScriptedResponse(status=503, json={}), False, "Could not connect"),
            (ConnectionError("boom"), False, "Could not connect"),
        ],
    )
    def test_the_credential_probe_maps_the_report_response(
        self, answer: Any, expected_valid: bool, message_fragment: str | None
    ) -> None:
        with scripted_network([answer]) as network:
            is_valid, message = validate_credentials("pm_token")

        assert is_valid is expected_valid
        if message_fragment is None:
            assert message is None
        else:
            assert message is not None and message_fragment in message
        # Setup waits on the probe, so a failed request gets no retry.
        assert len(network.requests_log) == 1
        request = network.requests_log[0]
        assert request.headers["authorization"] == "Bearer pm_token"
        assert request.json()["dateFilter"] == {"start": "2026-10-13", "end": "2026-10-13"}
