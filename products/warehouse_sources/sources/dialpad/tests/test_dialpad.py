from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import time_machine

from parameterized import parameterized

from products.warehouse_sources.sources.dialpad._config import DialpadSourceConfig
from products.warehouse_sources.sources.dialpad.dialpad import DialpadResumeConfig, to_epoch_millis
from products.warehouse_sources.sources.dialpad.source import DialpadSource
from products.warehouse_sources.sources.sdk.testing import RecordedRequest, ScriptedResponse, SourceDriver, route

# 2026-07-21T12:00:00Z, and the same moment less the three-hour lookback.
WATERMARK = datetime(2026, 7, 21, 12, tzinfo=UTC)
WATERMARK_MS = 1784635200000
LOOKBACK_START_MS = WATERMARK_MS - 3 * 60 * 60 * 1000


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)


def _driver() -> SourceDriver:
    return SourceDriver(DialpadSource(), DialpadSourceConfig(api_key="dp_test_key"))


def _page(items: Any, cursor: str | None = None) -> ScriptedResponse:
    body: dict[str, Any] = {"items": items}
    if cursor is not None:
        body["cursor"] = cursor
    return ScriptedResponse(json=body)


def test_list_walks_cursor_pages_to_the_last_page() -> None:
    result = _driver().run(
        "users",
        [
            _page([{"id": "1"}, {"id": "2"}], cursor="c2"),
            # The Dialpad spec allows `items: null` on a page.
            _page(None, cursor="c3"),
            _page([{"id": "3"}]),
        ],
    )

    assert result.raised is None
    assert result.paths == ["/api/v2/users"] * 3
    assert result.params("cursor") == [None, "c2", "c3"]
    assert result.params("state") == ["all"] * 3
    assert result.requests[0].headers["authorization"] == "Bearer dp_test_key"
    assert [row["id"] for row in result.rows] == ["1", "2", "3"]
    assert result.committed_states == [DialpadResumeConfig(cursor="c2"), DialpadResumeConfig(cursor="c3")]


def test_resume_continues_from_the_saved_cursor() -> None:
    result = _driver().run(
        "contacts",
        [_page([{"id": "c_9"}])],
        resume_state=DialpadResumeConfig(cursor="saved"),
    )

    assert result.raised is None
    assert result.params("cursor") == ["saved"]
    assert result.params("include_local") == ["true"]


@parameterized.expand(
    [
        ("incremental_with_watermark", "date_started", True, WATERMARK, str(LOOKBACK_START_MS)),
        ("first_incremental_sync", "date_started", True, None, None),
        ("full_refresh", "date_started", False, WATERMARK, None),
    ]
)
def test_calls_request_shaping(
    _name: str,
    incremental_field: str,
    should_use_incremental_field: bool,
    last_value: datetime | None,
    expected_started_after: str | None,
) -> None:
    result = _driver().run(
        "calls",
        [_page([{"call_id": "1"}], cursor="next"), _page([{"call_id": "2"}])],
        incremental_field=incremental_field,
        should_use_incremental_field=should_use_incremental_field,
        db_incremental_field_last_value=last_value,
    )

    assert result.raised is None
    assert result.params("started_after") == [expected_started_after] * 2
    assert result.params("include_anonymized") == ["true"] * 2
    assert result.params("cursor") == [None, "next"]
    assert result.response is not None
    assert result.response.sort_mode == "desc"


def test_calls_convert_epoch_millisecond_timestamps_to_utc_datetimes() -> None:
    result = _driver().run(
        "calls",
        [
            _page(
                [
                    {
                        "call_id": "1",
                        "date_started": WATERMARK_MS,
                        "date_ended": str(WATERMARK_MS + 1500),
                        "date_connected": None,
                        "date_rang": "",
                        "duration": 1500.0,
                    }
                ]
            )
        ],
    )

    assert result.raised is None
    assert result.rows == [
        {
            "call_id": "1",
            "date_started": WATERMARK,
            "date_ended": datetime(2026, 7, 21, 12, 0, 1, 500000, tzinfo=UTC),
            "date_connected": None,
            "date_rang": "",
            "duration": 1500.0,
        }
    ]


@parameterized.expand(
    [
        ("labels", {"labels": ["Sale", "Follow up"]}, [{"label": "Sale"}, {"label": "Follow up"}]),
        ("null_labels", {"labels": None}, []),
    ]
)
def test_call_labels_become_one_row_per_label(_name: str, body: dict[str, Any], expected: list[dict]) -> None:
    result = _driver().run("call_labels", [ScriptedResponse(json=body)])

    assert result.raised is None
    assert result.paths == ["/api/v2/calllabels"]
    assert result.rows == expected


@parameterized.expand(
    [
        ("aware_datetime", WATERMARK, LOOKBACK_START_MS),
        ("naive_datetime_is_utc", datetime(2026, 7, 21, 12), LOOKBACK_START_MS),
        ("date", date(2026, 7, 21), WATERMARK_MS - 15 * 60 * 60 * 1000),
        ("iso_string", "2026-07-21T12:00:00+00:00", LOOKBACK_START_MS),
        ("epoch_millis", WATERMARK_MS, LOOKBACK_START_MS),
        ("none", None, None),
    ]
)
def test_to_epoch_millis_applies_the_lookback(_name: str, value: Any, expected: int | None) -> None:
    assert to_epoch_millis(value) == expected


@parameterized.expand(
    [
        ("call_center_operators", "/api/v2/callcenters", "call_center_id"),
        ("office_operators", "/api/v2/offices", "parent_office_id"),
    ]
)
def test_operators_become_one_row_per_user_and_room(_name: str, parent_path: str, parent_column: str) -> None:
    result = _driver().run(
        _name,
        route(
            {
                parent_path: [_page([{"id": "10"}], cursor="p2"), _page([{"id": "20"}, {"id": "30"}])],
                f"{parent_path}/10/operators": [
                    ScriptedResponse(json={"users": [{"id": "u1", "office_id": "99"}], "rooms": [{"id": "r1"}]})
                ],
                # A deleted parent has no operators left.
                f"{parent_path}/20/operators": [ScriptedResponse(status=404, json={})],
                f"{parent_path}/30/operators": [ScriptedResponse(json={"users": None})],
            }
        ),
    )

    assert result.raised is None
    assert [r.param("cursor") for r in result.requests if r.path == parent_path] == [None, "p2"]
    assert result.rows == [
        {"id": "u1", "office_id": "99", "operator_type": "user", parent_column: "10"},
        {"id": "r1", "operator_type": "room", parent_column: "10"},
    ]


def test_channel_members_walk_each_channel_and_resume_from_the_saved_fanout_state() -> None:
    script = {
        "/api/v2/channels": [_page([{"id": "1"}, {"id": "2"}])],
        "/api/v2/channels/1/members": [_page([{"id": 5, "name": "Ada"}], cursor="m2"), _page([{"id": 6}])],
        "/api/v2/channels/2/members": [_page([{"id": 5, "name": "Ada"}])],
    }
    result = _driver().run("channel_members", route(script))

    assert result.raised is None
    assert result.rows == [
        {"id": 5, "name": "Ada", "channel_id": "1"},
        {"id": 6, "channel_id": "1"},
        {"id": 5, "name": "Ada", "channel_id": "2"},
    ]
    saved = result.committed_states[0]
    assert isinstance(saved, DialpadResumeConfig) and saved.cursor is None and saved.fanout_state

    resumed = _driver().run(
        "channel_members",
        route(
            {
                "/api/v2/channels": [_page([{"id": "1"}, {"id": "2"}])],
                "/api/v2/channels/1/members": [_page([{"id": 6}])],
                "/api/v2/channels/2/members": [_page([{"id": 5, "name": "Ada"}])],
            }
        ),
        resume_state=saved,
    )

    assert resumed.raised is None
    assert [(r.path, r.param("cursor")) for r in resumed.requests if r.path.endswith("/members")] == [
        ("/api/v2/channels/1/members", "m2"),
        ("/api/v2/channels/2/members", None),
    ]


def test_scorecards_fan_out_over_each_target_type_and_state() -> None:
    targets = {
        "/api/v2/offices": [{"id": "o1"}],
        "/api/v2/callcenters": [{"id": "c1"}],
        "/api/v2/coachingteams": [],
    }

    def answer(request: RecordedRequest) -> ScriptedResponse:
        if request.path in targets:
            return _page(targets[request.path])
        if (request.param("target_id"), request.param("state")) == ("c1", "archived"):
            if request.param("cursor") is None:
                return _page([{"id": 1, "state": "archived"}], cursor="s2")
            return _page([{"id": 2, "state": "archived"}])
        return _page(None)

    result = _driver().run("scorecards", answer)

    assert result.raised is None
    scorecard_requests = [
        (r.param("target_type"), r.param("target_id"), r.param("state"), r.param("cursor"))
        for r in result.requests
        if r.path == "/api/v2/scorecards"
    ]
    assert scorecard_requests == [
        ("office", "o1", "active", None),
        ("office", "o1", "archived", None),
        ("office", "o1", "draft", None),
        ("callcenter", "c1", "active", None),
        ("callcenter", "c1", "archived", None),
        ("callcenter", "c1", "archived", "s2"),
        ("callcenter", "c1", "draft", None),
    ]
    assert result.rows == [
        {"id": 1, "state": "archived", "target_type": "callcenter", "target_id": "c1"},
        {"id": 2, "state": "archived", "target_type": "callcenter", "target_id": "c1"},
    ]


def test_coaching_team_members_read_one_items_page_per_team() -> None:
    result = _driver().run(
        "coaching_team_members",
        route(
            {
                "/api/v2/coachingteams": [_page([{"id": "7"}, {"id": "8"}])],
                # The members list documents no `cursor` param, so a `cursor` in the body is not followed.
                "/api/v2/coachingteams/7/members": [
                    _page([{"id": 1, "role": "coach"}, {"id": 2, "role": "trainee"}], cursor="ignored")
                ],
                "/api/v2/coachingteams/8/members": [ScriptedResponse(status=404, json={})],
            }
        ),
    )

    assert result.raised is None
    assert [r.path for r in result.requests if r.path.endswith("/members")] == [
        "/api/v2/coachingteams/7/members",
        "/api/v2/coachingteams/8/members",
    ]
    assert result.rows == [
        {"id": 1, "role": "coach", "coaching_team_id": "7"},
        {"id": 2, "role": "trainee", "coaching_team_id": "7"},
    ]


def test_dispositions_fan_out_over_each_target_type() -> None:
    targets = {
        "/api/v2/offices": [{"id": "o1"}],
        "/api/v2/callcenters": [{"id": "c1"}],
        "/api/v2/coachingteams": [{"id": "t1"}],
    }

    def answer(request: RecordedRequest) -> ScriptedResponse:
        if request.path in targets:
            return _page(targets[request.path])
        if request.param("target_id") == "c1":
            return _page([{"id": 4, "name": "Outcome"}])
        return _page(None)

    result = _driver().run("dispositions", answer)

    assert result.raised is None
    assert [
        (r.param("target_type"), r.param("target_id"), r.param("state"))
        for r in result.requests
        if r.path == "/api/v2/dispositions"
    ] == [("office", "o1", None), ("callcenter", "c1", None), ("coachingteam", "t1", None)]
    assert result.rows == [{"id": 4, "name": "Outcome", "target_type": "callcenter", "target_id": "c1"}]


@parameterized.expand(
    [
        # A target deleted after the target list has no dispositions left.
        ("dispositions_skip_the_target", "dispositions", False),
        # A scorecards 404 still fails the run, so a 404 for every target can't empty the table.
        ("scorecards_fail", "scorecards", True),
    ]
)
def test_a_404_for_a_target(_name: str, endpoint: str, should_raise: bool) -> None:
    def answer(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/api/v2/offices":
            return _page([{"id": "o1"}])
        if request.param("target_id") == "o1":
            return ScriptedResponse(status=404, json={})
        return _page(None)

    result = _driver().run(endpoint, answer)

    assert (result.raised is not None) == should_raise
    assert result.rows == []


DIGITAL_NOW = datetime(2026, 7, 21, 12, tzinfo=UTC)


def _session_ranges(result: Any) -> list[tuple[str | None, str | None, str | None]]:
    return [
        (r.param("start_date"), r.param("end_date"), r.param("cursor"))
        for r in result.requests
        if r.path == "/api/v2/digital/sessionsdata"
    ]


@parameterized.expand(
    [
        (
            "incremental_with_watermark_starts_three_days_early",
            True,
            datetime(2026, 7, 10, 12, tzinfo=UTC),
            [
                ("2026-07-07T11:59:59Z", "2026-07-13T12:00:00Z"),
                ("2026-07-13T11:59:59Z", "2026-07-19T12:00:00Z"),
            ],
        ),
        (
            "full_refresh_ignores_the_watermark",
            False,
            datetime(2026, 7, 10, 12, tzinfo=UTC),
            [("2025-07-21T11:59:59Z", "2025-07-27T12:00:00Z")],
        ),
    ]
)
@time_machine.travel(DIGITAL_NOW, tick=False)
def test_digital_sessions_read_the_range_in_windows_shorter_than_seven_days(
    _name: str,
    should_use_incremental_field: bool,
    last_value: datetime | None,
    expected_first_ranges: list[tuple[str, str]],
) -> None:
    result = _driver().run(
        "digital_sessions",
        lambda request: _page(None),
        incremental_field="created_at",
        should_use_incremental_field=should_use_incremental_field,
        db_incremental_field_last_value=last_value,
    )

    assert result.raised is None
    ranges = [(start, end) for start, end, _cursor in _session_ranges(result)]
    assert ranges[: len(expected_first_ranges)] == expected_first_ranges
    assert ranges[-1][1] == "2026-07-21T12:00:00Z"
    for start, end in ranges:
        assert end is not None and start is not None
        assert datetime.fromisoformat(end) - datetime.fromisoformat(start) < timedelta(days=7)
    assert result.response is not None
    assert result.response.sort_mode is None


RUN_START = "2026-07-10T11:00:00Z"


@time_machine.travel(DIGITAL_NOW, tick=False)
def test_digital_sessions_keep_each_session_once_and_resume_inside_a_window() -> None:
    first_window = [
        # Created before the run, and ended inside the first range.
        {"session_id": "early", "created_at": "2026-07-10T09:00:00Z", "ended_at": "2026-07-11T00:00:00Z"},
        {"session_id": "a", "created_at": "2026-07-12T00:00:00Z"},
        # Spans the boundary, so the next range returns it as well.
        {"session_id": "span", "created_at": "2026-07-16T10:30:00+00:00", "ended_at": "1784635200000"},
        {"session_id": "early_2", "created_at": "2026-07-09T00:00:00Z", "ended_at": "2026-07-12T00:00:00Z"},
        # Both ranges include their boundary second, so both return these two.
        {"session_id": "boundary", "created_at": "2026-07-16T11:00:00Z"},
        {"session_id": "ended_at_boundary", "created_at": "2026-07-08T00:00:00Z", "ended_at": "2026-07-16T11:00:00Z"},
    ]
    second_window = [
        {"session_id": "span", "created_at": "2026-07-16T10:30:00+00:00", "ended_at": "1784635200000"},
        {"session_id": "boundary", "created_at": "2026-07-16T11:00:00Z"},
        {"session_id": "ended_at_boundary", "created_at": "2026-07-08T00:00:00Z", "ended_at": "2026-07-16T11:00:00Z"},
        # Created before the run, and ended inside the second range.
        {"session_id": "late_end", "created_at": "2026-07-08T00:00:00Z", "ended_at": "2026-07-18T00:00:00Z"},
    ]

    def answer(request: RecordedRequest) -> ScriptedResponse:
        if request.param("start_date") == "2026-07-10T10:59:59Z":
            if request.param("cursor") is None:
                return _page(first_window[:2], cursor="w1p2")
            return _page(first_window[2:])
        return _page(second_window)

    def run(resume_state: DialpadResumeConfig | None = None) -> Any:
        return _driver().run(
            "digital_sessions",
            answer,
            incremental_field="created_at",
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2026, 7, 13, 11, tzinfo=UTC),
            resume_state=resume_state,
        )

    result = run()

    assert result.raised is None
    assert [row["session_id"] for row in result.rows] == [
        "early",
        "a",
        "span",
        "early_2",
        "boundary",
        "ended_at_boundary",
        "late_end",
    ]
    assert result.rows[2]["created_at"] == datetime(2026, 7, 16, 10, 30, tzinfo=UTC)
    assert result.rows[2]["ended_at"] == WATERMARK
    saved = DialpadResumeConfig(
        cursor="w1p2", window_start=RUN_START, window_end="2026-07-16T11:00:00Z", run_start=RUN_START
    )
    assert result.committed_states[:2] == [
        saved,
        DialpadResumeConfig(window_start="2026-07-16T11:00:00Z", run_start=RUN_START),
    ]

    resumed = run(saved)

    assert resumed.raised is None
    assert _session_ranges(resumed) == [
        ("2026-07-10T10:59:59Z", "2026-07-16T11:00:00Z", "w1p2"),
        ("2026-07-16T10:59:59Z", "2026-07-21T12:00:00Z", None),
    ]
    assert [row["session_id"] for row in resumed.rows] == [
        "span",
        "early_2",
        "boundary",
        "ended_at_boundary",
        "late_end",
    ]

    # A cursor saved in the last range of an earlier attempt keeps that range's end date, and the
    # resumed range still drops the sessions that an earlier range of the run kept.
    resumed_last_range = run(
        DialpadResumeConfig(
            cursor="c9",
            window_start="2026-07-16T11:00:00Z",
            window_end="2026-07-21T00:00:00Z",
            run_start=RUN_START,
        )
    )

    assert resumed_last_range.raised is None
    assert _session_ranges(resumed_last_range) == [
        ("2026-07-16T10:59:59Z", "2026-07-21T00:00:00Z", "c9"),
        ("2026-07-20T23:59:59Z", "2026-07-21T12:00:00Z", None),
    ]
    assert [row["session_id"] for row in resumed_last_range.rows] == ["boundary", "ended_at_boundary", "late_end"]
