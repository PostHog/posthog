from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, _create_person, flush_persons_and_events
from unittest.mock import patch

from django.utils.timezone import now

from dateutil.relativedelta import relativedelta
from parameterized import parameterized

from posthog.hogql.editor_assist_metrics import HOGQL_DATABASE_BUILD_TOTAL

from posthog.clickhouse.query_tagging import Feature, Product, get_query_tags
from posthog.constants import AvailableFeature
from posthog.models.integration import Integration
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.facade.api import upsert_property_access_control
from products.access_control.backend.facade.contracts import PropertyAccessLevel, UpsertPropertyAccessControlInput
from products.error_tracking.backend.facade.query_utils import (
    ISSUE_BREAKDOWN_TOP_VALUES,
    MAX_MISSING_SYMBOLS_FRAME_IDS,
    MAX_STACK_FRAMES,
    BreakdownRange,
    breakdown_query_date_range,
    build_issue_event_where,
    build_issue_filters,
    build_search_query,
    build_sparkline,
    build_trend,
    dedupe_repeated_stacktraces,
    map_issue_breakdown,
    normalize_stacktrace,
    resolve_breakdown_range,
    unresolved_in_app_frame_ids,
)
from products.error_tracking.backend.hogql_queries.error_tracking_query_runner import ErrorTrackingQueryRunner
from products.error_tracking.backend.models import (
    ErrorTrackingExternalReference,
    ErrorTrackingIssue,
    ErrorTrackingIssueAssignment,
    ErrorTrackingIssueFingerprintV2,
    ErrorTrackingStackFrame,
    sync_issues_to_clickhouse,
)
from products.error_tracking.backend.tests.api.issue_summary_states import (
    STORED_CONTENT,
    SUMMARY_STATES,
    lock_held,
    summary_state,
)
from products.event_definitions.backend.models import PropertyDefinition


class FakeQueryResponse:
    def __init__(self, data: dict[str, object]) -> None:
        self.data = data

    def model_dump(self, *, mode: str = "json") -> dict[str, object]:
        return self.data


def test_issue_event_search_escapes_like_wildcards_and_quotes() -> None:
    where = build_issue_event_where("01936e7f-d7ff-7314-b2d4-7627981e34f0", r"a%_'\\")

    assert where[0] == "ifNull(issue_id, event_issue_id) = toUUID('01936e7f-d7ff-7314-b2d4-7627981e34f0')"
    assert r"\%" in where[1]
    assert r"\_" in where[1]
    assert r"\'" in where[1]
    assert r"\\" in where[1]


def test_search_query_preserves_quotes() -> None:
    assert build_search_query({"searchQuery": "can't read property"}) == "can't read property"
    assert build_search_query({"searchQuery": '"cannot read"', "filePath": "src/app.ts"}) == '"cannot read" src/app.ts'


def test_release_filter_adds_substring_prefilter() -> None:
    filters = build_issue_filters({"release": "2026.04.24"})

    assert filters[0] == {
        "type": "hogql",
        "key": "position(toString(properties.$exception_release), '2026.04.24') > 0",
    }
    assert "properties.$exception_release.version" in str(filters[1]["key"])


@parameterized.expand(
    [
        ("float values", [1.0, 2.5], 2, [1.0, 2.5]),
        ("doubled odd resolution adds pairs back together", [1, 0, 2, 3, 0, 1], 3, [1, 5, 1]),
    ]
)
def test_build_sparkline(_name: str, volume_range: list[float], volume_resolution: int, expected: list[float]) -> None:
    assert build_sparkline({"aggregations": {"volumeRange": volume_range}}, volume_resolution) == expected


OLD_FIRST_SEEN = datetime(2026, 4, 1, tzinfo=UTC)


@parameterized.expand(
    [
        ("increasing", [2, 2, 5, 5], OLD_FIRST_SEEN, {"direction": "increasing", "change_percent": 150}),
        ("decreasing", [5, 5, 2, 2], OLD_FIRST_SEEN, {"direction": "decreasing", "change_percent": -60}),
        ("small change is stable", [4, 4, 5, 4], OLD_FIRST_SEEN, {"direction": "stable"}),
        (
            "20% drop is stable",
            [3, 2, 2, 2],
            OLD_FIRST_SEEN,
            {"direction": "stable", "change_percent": -20},
        ),
        (
            "25% drop is decreasing",
            [2, 2, 1, 2],
            OLD_FIRST_SEEN,
            {"direction": "decreasing", "change_percent": -25},
        ),
        ("first seen in the current half", [0, 0, 1, 3], datetime(2026, 4, 23, 6, tzinfo=UTC), {"direction": "new"}),
        ("quiet before the current half", [0, 0, 1, 3], OLD_FIRST_SEEN, {"direction": "increasing"}),
        ("odd bucket count leaves the middle out", [1, 9, 1], OLD_FIRST_SEEN, {"direction": "stable"}),
    ]
)
def test_build_trend(_name: str, values: list[int], first_seen: datetime, expected: dict[str, object]) -> None:
    start = datetime(2026, 4, 21, tzinfo=UTC)
    buckets = [
        {"label": (start + timedelta(days=index)).isoformat(), "value": value} for index, value in enumerate(values)
    ]
    trend = build_trend({"aggregations": {"volume_buckets": buckets}}, first_seen)
    assert trend is not None
    assert {key: trend.get(key) for key in expected} == expected


def test_normalize_stacktrace_keeps_the_frames_closest_to_the_error() -> None:
    frames = [{"mangled_name": f"frame_{index}", "in_app": True} for index in range(MAX_STACK_FRAMES + 20)]

    stacktrace = normalize_stacktrace({"frames": frames}, only_app_frames=True)

    assert stacktrace is not None
    kept = cast(list[dict[str, object]], stacktrace["frames"])
    assert len(kept) == MAX_STACK_FRAMES
    assert kept[0]["mangled_name"] == "frame_20"
    assert kept[-1]["mangled_name"] == f"frame_{MAX_STACK_FRAMES + 19}"
    assert stacktrace["frames_omitted"] == 20


def test_normalize_stacktrace_does_not_mark_a_short_stack() -> None:
    stacktrace = normalize_stacktrace({"frames": [{"mangled_name": "main", "in_app": True}]}, only_app_frames=True)

    assert stacktrace is not None
    assert "frames_omitted" not in stacktrace


def test_unresolved_in_app_frame_ids_keeps_the_distinct_frames_closest_to_the_error() -> None:
    frames = [
        {"raw_id": f"frame_{index}/0", "in_app": True, "resolved": False}
        for index in range(MAX_MISSING_SYMBOLS_FRAME_IDS + 20)
    ]
    recursion = {"raw_id": "recursion/0", "in_app": True, "resolved": False}
    stacktrace = {"frames": [*frames, recursion, recursion, recursion]}

    frame_ids = unresolved_in_app_frame_ids({"$exception_list": [{"stacktrace": stacktrace}]})

    assert len(frame_ids) == MAX_MISSING_SYMBOLS_FRAME_IDS
    assert frame_ids[0] == "recursion/0"
    assert frame_ids[-1] == "frame_21/0"


def test_dedupe_repeated_stacktraces_references_the_first_copy_of_the_stack() -> None:
    def exception(line: int) -> dict[str, object]:
        frame = {"mangled_name": "submitOrder", "line": line, "in_app": True}
        return {"type": "TypeError", "stacktrace": {"frames": [frame]}}

    def event(uuid: str, *lines: int) -> dict[str, object]:
        return {"uuid": uuid, "properties": {"$exception_list": [exception(line) for line in lines]}}

    events = dedupe_repeated_stacktraces(
        [
            # Two exceptions with different stacks, then an exception that repeats the first stack in the same event.
            event("event-1", 42, 43, 42),
            event("event-2", 43),
            event("event-3", 44),
        ]
    )

    stacks = [[exception["stacktrace"] for exception in cast(Any, e["properties"])["$exception_list"]] for e in events]
    assert stacks[0][0]["frames"][0]["line"] == 42
    assert stacks[0][1]["frames"][0]["line"] == 43
    assert stacks[0][2] == {"same_as_event": "event-1", "same_as_exception": 0}
    assert stacks[1][0] == {"same_as_event": "event-1", "same_as_exception": 1}
    assert stacks[2][0]["frames"][0]["line"] == 44


BREAKDOWN_NOW = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)


@parameterized.expand(
    [
        ("short_relative_range", {"date_from": "-7d"}, BREAKDOWN_NOW - timedelta(days=7), BREAKDOWN_NOW, False),
        ("long_relative_range", {"date_from": "-90d"}, BREAKDOWN_NOW - timedelta(days=30), BREAKDOWN_NOW, True),
        ("unbounded_range", {"date_from": "all"}, BREAKDOWN_NOW - timedelta(days=30), BREAKDOWN_NOW, True),
        (
            "long_explicit_range",
            {"date_from": "2026-01-01T00:00:00Z", "date_to": "2026-03-01T00:00:00Z"},
            datetime(2026, 1, 30, tzinfo=UTC),
            datetime(2026, 3, 1, tzinfo=UTC),
            True,
        ),
    ]
)
def test_resolve_breakdown_range_limits_the_range_to_30_days(
    _name: str,
    date_range: dict[str, object],
    expected_from: datetime,
    expected_to: datetime,
    expected_limited: bool,
) -> None:
    assert resolve_breakdown_range(date_range, ZoneInfo("UTC"), BREAKDOWN_NOW) == BreakdownRange(
        date_from=expected_from, date_to=expected_to, range_limited=expected_limited
    )


def test_map_issue_breakdown_drops_empty_values_and_dimensions() -> None:
    long_path = "/" + "a" * 500
    null_label = "$$_posthog_breakdown_null_$$"
    results: dict[str, object] = {
        "$pathname": {
            "values": [{"value": long_path, "count": 3}, {"value": null_label, "count": 1}],
            "total_count": 4,
        },
        "$current_url": {"values": [{"value": "https://example.test/a", "count": 3}], "total_count": 4},
        "$browser": {"values": [{"value": "Chrome", "count": 4}], "total_count": 4},
        "$os": {"values": [{"value": null_label, "count": 4}], "total_count": 4},
        "$session_id": {
            "values": [{"value": null_label, "count": 2}, {"value": "session-1", "count": 2}],
            "total_count": 4,
        },
    }

    breakdown = map_issue_breakdown(results)

    assert breakdown["occurrences"] == 4
    assert breakdown["sample_session_ids"] == ["session-1"]
    top_values = cast(dict[str, Any], breakdown["top_values"])
    # The URL is left out when the events have a path, and a dimension with only missing values is left out.
    assert set(top_values) == {"path", "browser"}
    assert top_values["browser"] == [{"value": "Chrome", "count": 4}]
    assert len(top_values["path"]) == 1
    assert top_values["path"][0]["count"] == 3
    assert len(top_values["path"][0]["value"]) == 200


def test_map_issue_breakdown_returns_urls_when_events_have_no_path() -> None:
    results: dict[str, object] = {
        "$pathname": {"values": [{"value": "", "count": 2}], "total_count": 2},
        "$current_url": {"values": [{"value": "https://api.example.test/orders", "count": 2}], "total_count": 2},
    }

    top_values = cast(dict[str, Any], map_issue_breakdown(results)["top_values"])

    assert top_values == {"url": [{"value": "https://api.example.test/orders", "count": 2}]}


@parameterized.expand(
    [
        ("relative_range_keeps_the_request", {"date_from": "-7d"}, {"date_from": "-7d", "date_to": None}, False),
        (
            "long_range_is_limited",
            {"date_from": "-90d"},
            {"date_from": (BREAKDOWN_NOW - timedelta(days=30)).isoformat(), "date_to": None},
            True,
        ),
        (
            "relative_date_to_is_resolved",
            {"date_from": "-7d", "date_to": "-1d"},
            {"date_from": "-7d", "date_to": (BREAKDOWN_NOW - timedelta(days=1)).isoformat()},
            False,
        ),
    ]
)
def test_breakdown_query_date_range(
    _name: str, date_range: dict[str, object], expected: dict[str, object], expected_limited: bool
) -> None:
    assert breakdown_query_date_range(date_range, ZoneInfo("UTC"), BREAKDOWN_NOW) == (expected, expected_limited)


def _database_builds() -> float:
    return sum(
        sample.value
        for metric in HOGQL_DATABASE_BUILD_TOTAL.collect()
        for sample in metric.samples
        if sample.name.endswith("_total")
    )


class TestErrorTrackingQueryAPI(ClickhouseTestMixin, APIBaseTest):
    issue_id = "01936e7f-d7ff-7314-b2d4-7627981e34f0"
    fingerprint = "issue-fingerprint"

    def setUp(self) -> None:
        super().setUp()
        _create_person(team=self.team, distinct_ids=["user-1"], is_identified=True)
        flush_persons_and_events()

    def create_issue(
        self,
        issue_id: str | None = None,
        fingerprint: str | None = None,
        severity: str | None = None,
    ) -> ErrorTrackingIssue:
        issue = ErrorTrackingIssue.objects.create(
            id=issue_id or self.issue_id, team=self.team, name="TypeError", severity=severity
        )
        ErrorTrackingIssueFingerprintV2.objects.create(
            team=self.team, issue=issue, fingerprint=fingerprint or self.fingerprint
        )
        # the query always uses the denormalized ClickHouse table, so mirror the issue state there
        sync_issues_to_clickhouse(issue_ids=[issue.id], team_id=self.team.pk)
        return issue

    def create_exception_event(
        self,
        *,
        issue_id: str | None = None,
        fingerprint: str | None = None,
        include_issue_id: bool = True,
        properties: dict[str, object] | None = None,
        timestamp: datetime | None = None,
    ) -> None:
        resolved_issue_id = issue_id or self.issue_id
        resolved_fingerprint = fingerprint or self.fingerprint
        event_properties = {
            "$exception_fingerprint": resolved_fingerprint,
            "$exception_types": ["TypeError"],
            "$exception_values": ["Cannot read properties of undefined"],
            **(properties or {}),
        }
        if include_issue_id:
            event_properties["$exception_issue_id"] = resolved_issue_id
        _create_event(
            distinct_id="user-1",
            event="$exception",
            team=self.team,
            properties=event_properties,
            timestamp=timestamp or now() - relativedelta(hours=1),
        )

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issues_list_accepts_typed_filters_and_matches_release_precisely(self) -> None:
        self.create_issue()
        self.create_exception_event(
            properties={
                "$lib": "posthog-js",
                "$browser": "Chrome",
                "$current_url": "https://example.test/checkout",
                "$exception_release": {
                    "id": "release-id-1",
                    "version": "2026.04.24",
                    "project": "posthog-js",
                    "timestamp": "2026-04-24T10:00:00Z",
                    "metadata": {"git": {"commit_id": "commit-123", "branch": "main"}},
                },
            }
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issues",
            data={
                "status": "all",
                "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"},
                "library": "posthog-js",
                "release": "2026.04.24",
                "fingerprint": self.fingerprint,
                "url": "/checkout",
                "filterGroup": [{"key": "$browser", "type": "event", "operator": "exact", "value": ["Chrome"]}],
            },
            format="json",
        )

        assert response.status_code == 200
        assert [row["id"] for row in response.json()["results"]] == [self.issue_id]
        assert "summary" not in response.json()["results"][0]

        project_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issues",
            data={
                "status": "all",
                "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"},
                "release": "posthog-js",
            },
            format="json",
        )

        assert project_response.status_code == 200
        assert project_response.json()["results"] == []

    @parameterized.expand(
        [
            ("relative", {"firstSeenAfter": "-1d"}, {"new"}),
            ("relative_minutes", {"firstSeenAfter": "-180M"}, {"new"}),
            ("absolute", {"firstSeenAfter": "2026-04-23T12:00:00Z"}, {"new"}),
            ("milliseconds", {"firstSeenAfter": "2026-04-24T10:00:00.500Z"}, set()),
            ("before_both", {"firstSeenAfter": "-3d"}, {"new", "old"}),
            (
                "filter_group_before",
                {
                    "filterGroup": [
                        {
                            "key": "first_seen",
                            "type": "error_tracking_issue",
                            "operator": "lt",
                            "value": "2026-04-23T12:00:00Z",
                        }
                    ]
                },
                {"old"},
            ),
        ]
    )
    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issues_list_filters_by_merged_issue_first_seen(
        self, _name: str, request_fields: dict[str, object], expected: set[str]
    ) -> None:
        old_issue_id = "01936e7f-d7ff-7314-b2d4-7627981e34f1"
        self.create_issue()
        self.create_issue(issue_id=old_issue_id, fingerprint="old-fingerprint")
        for issue_id, first_seen in [
            (self.issue_id, (now() - timedelta(hours=2)).replace(microsecond=200000)),
            (old_issue_id, now() - timedelta(days=2)),
        ]:
            ErrorTrackingIssueFingerprintV2.objects.filter(team=self.team, issue_id=issue_id).update(
                first_seen=first_seen
            )
        ErrorTrackingIssueFingerprintV2.objects.create(
            team=self.team, issue_id=old_issue_id, fingerprint="new-fingerprint-on-old-issue"
        )
        with time_machine.travel("2026-04-24T12:00:01Z", tick=False):
            sync_issues_to_clickhouse(issue_ids=[self.issue_id, old_issue_id], team_id=self.team.pk)
        self.create_exception_event()
        self.create_exception_event(issue_id=old_issue_id, fingerprint="new-fingerprint-on-old-issue")
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issues",
            data={
                "status": "all",
                "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"},
                **request_fields,
            },
            format="json",
        )

        assert response.status_code == 200
        ids_by_name = {"new": self.issue_id, "old": old_issue_id}
        assert {row["id"] for row in response.json()["results"]} == {ids_by_name[name] for name in expected}

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_queries_return_severity(self) -> None:
        self.create_issue(severity=ErrorTrackingIssue.Severity.HIGH)
        self.create_exception_event()
        flush_persons_and_events()

        list_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issues",
            data={"status": "all", "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"}},
            format="json",
        )
        detail_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id, "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"}},
            format="json",
        )

        assert list_response.status_code == 200
        assert list_response.json()["results"][0]["severity"] == "high"
        assert detail_response.status_code == 200
        assert detail_response.json()["severity"] == "high"

    @parameterized.expand(
        [
            ({"filterGroup": [{"key": "1 = 1", "type": "hogql", "value": "1"}]}, "HogQL property filters"),
            *(
                (
                    {
                        "filterGroup": [
                            {"key": "first_seen", "type": "error_tracking_issue", "operator": op, "value": v}
                        ]
                    },
                    "firstSeenAfter",
                )
                for op, v in [
                    ("gt", "-24h"),
                    ("gte", "-24h"),
                    ("lt", "-24h"),
                    ("lte", "-24h"),
                    ("is_date_after", "-24h"),
                    ("is_date_before", "-24h"),
                    ("gt", "-24H"),
                    ("gt", "yesterday"),
                ]
            ),
            ({"firstSeenAfter": "yesterday"}, "firstSeenAfter"),
            ({"firstSeenAfter": "-100000y"}, "firstSeenAfter"),
        ]
    )
    def test_rejects_unsupported_filters(self, request_fields: dict[str, object], message: str) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issues",
            data=request_fields,
            format="json",
        )

        assert response.status_code == 400
        assert message in str(response.json())

    def test_rejects_invalid_person_id(self) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issues",
            data={"personId": "not-a-uuid"},
            format="json",
        )

        assert response.status_code == 400

    @parameterized.expand([("too_large", 201), ("time_unit", "day")])
    def test_rejects_invalid_volume_resolution_with_accepted_values(self, _name: str, value: object) -> None:
        query_response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            data={
                "query": {
                    "kind": "ErrorTrackingQuery",
                    "orderBy": "last_seen",
                    "dateRange": {"date_from": "-7d"},
                    "volumeResolution": value,
                    "withAggregations": True,
                }
            },
            format="json",
        )
        assert query_response.status_code == 400
        assert "volumeResolution" in query_response.json()["detail"]

        list_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issues",
            data={"volumeResolution": value},
            format="json",
        )
        detail_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id, "volumeResolution": value},
            format="json",
        )

        for response in (list_response, detail_response):
            assert response.status_code == 400
            assert "integer bucket count from 0 to 200" in response.content.decode()

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issues_list_filters_by_assignee(self) -> None:
        self.create_issue()
        self.create_exception_event()
        ErrorTrackingIssueAssignment.objects.create(issue_id=self.issue_id, user=self.user, team=self.team)
        # re-sync with a strictly newer version so the assignment wins argMax over the create-time row
        with time_machine.travel(now() + timedelta(seconds=1), tick=False):
            sync_issues_to_clickhouse(issue_ids=[self.issue_id], team_id=self.team.pk)
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issues",
            data={
                "status": "all",
                "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"},
                "assignee": {"type": "user", "id": self.user.pk},
            },
            format="json",
        )

        assert response.status_code == 200
        assert [row["id"] for row in response.json()["results"]] == [self.issue_id]

    def test_issues_list_tags_clickhouse_queries(self) -> None:
        observed_tags: list[tuple[object, object]] = []

        def calculate(_runner: object) -> FakeQueryResponse:
            tags = get_query_tags()
            observed_tags.append((tags.product, tags.feature))
            return FakeQueryResponse({"results": [], "hasMore": False, "limit": 25, "offset": 0})

        with patch("products.error_tracking.backend.facade.queries.ErrorTrackingQueryRunner.calculate", calculate):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issues",
                data={"limit": 1},
                format="json",
            )

        assert response.status_code == 200
        assert observed_tags == [(Product.ERROR_TRACKING, Feature.QUERY)]

    @parameterized.expand(
        [
            ("counts_only", {"volumeResolution": 0}, 1, False),
            ("with_volume", {"volumeResolution": 1}, 1, True),
        ]
    )
    def test_issues_list_returns_compact_rows(
        self, _name: str, data: dict[str, object], expected_resolution: int, expect_volume: bool
    ) -> None:
        observed_queries: list[tuple[int, int | None]] = []

        def calculate(runner: ErrorTrackingQueryRunner) -> FakeQueryResponse:
            observed_queries.append((runner.query.volumeResolution, runner.query.limit))
            issue = {
                "id": self.issue_id,
                "name": "TypeError",
                "description": "x" * 2000,
                "status": "active",
                "aggregations": {
                    "occurrences": 3,
                    "users": 2,
                    "sessions": 1,
                    "volumeRange": [3],
                    "volume_buckets": [{"label": "2026-04-17T12:00:00+00:00", "value": 3}],
                },
            }
            return FakeQueryResponse({"results": [issue], "hasMore": False, "limit": 10, "offset": 0})

        with patch("products.error_tracking.backend.facade.queries.ErrorTrackingQueryRunner.calculate", calculate):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issues",
                data=data,
                format="json",
            )

        assert response.status_code == 200
        assert observed_queries == [(expected_resolution, 10)]
        row = response.json()["results"][0]
        assert len(row["description"]) == 300
        assert row["description"].endswith("[truncated from 2000 chars]")
        assert row["aggregations"]["occurrences"] == 3
        assert ("volumeRange" in row["aggregations"]) is expect_volume
        assert ("volume_buckets" in row["aggregations"]) is expect_volume

    @parameterized.expand([("without_breakdown", False), ("with_breakdown", True)])
    def test_issue_detail_builds_one_database_per_principal(self, _name: str, include_breakdown: bool) -> None:
        self.create_issue()
        self.create_exception_event(properties={"$lib": "web"})
        flush_persons_and_events()
        builds_before = _database_builds()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id, "includeBreakdown": include_breakdown},
            format="json",
        )

        assert response.status_code == 200
        # One for the issue query, which runs without a user, and one for the queries that run as the user.
        assert _database_builds() - builds_before == 2

    def test_issue_detail_tags_clickhouse_queries(self) -> None:
        self.create_issue()
        observed_tags: list[tuple[object, object]] = []

        def calculate_issue(_runner: object) -> FakeQueryResponse:
            tags = get_query_tags()
            observed_tags.append((tags.product, tags.feature))
            return FakeQueryResponse(
                {
                    "results": [
                        {"id": self.issue_id, "name": "TypeError", "description": "Cannot read", "status": "active"}
                    ]
                }
            )

        def calculate_event(_runner: object) -> FakeQueryResponse:
            tags = get_query_tags()
            observed_tags.append((tags.product, tags.feature))
            return FakeQueryResponse({"columns": [], "results": []})

        with (
            patch(
                "products.error_tracking.backend.facade.queries.ErrorTrackingQueryRunner.calculate",
                calculate_issue,
            ),
            patch(
                "products.error_tracking.backend.presentation.views.query.EventsQueryRunner.calculate", calculate_event
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issue",
                data={"issueId": self.issue_id},
                format="json",
            )

        assert response.status_code == 200
        assert observed_tags == [(Product.ERROR_TRACKING, Feature.QUERY)] * 3

    def test_issue_detail_does_not_expand_fingerprints(self) -> None:
        self.create_issue()
        observed_volume_resolutions: list[int] = []
        observed_filter_groups: list[dict[str, object] | None] = []

        def calculate_issue(runner: ErrorTrackingQueryRunner) -> FakeQueryResponse:
            observed_volume_resolutions.append(runner.query.volumeResolution)
            observed_filter_groups.append(
                runner.query.filterGroup.model_dump(mode="json") if runner.query.filterGroup else None
            )
            return FakeQueryResponse(
                {
                    "results": [
                        {"id": self.issue_id, "name": "TypeError", "description": "Cannot read", "status": "active"}
                    ]
                }
            )

        def calculate_event(_runner: object) -> FakeQueryResponse:
            return FakeQueryResponse({"columns": [], "results": []})

        with (
            patch(
                "products.error_tracking.backend.facade.queries.ErrorTrackingQueryRunner.calculate",
                calculate_issue,
            ),
            patch(
                "products.error_tracking.backend.presentation.views.query.EventsQueryRunner.calculate", calculate_event
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issue",
                data={"issueId": self.issue_id, "volumeResolution": 0},
                format="json",
            )

        assert response.status_code == 200
        assert observed_volume_resolutions == [2]
        assert observed_filter_groups == [None]

    def test_issue_detail_without_fingerprints_has_no_filter_group(self) -> None:
        ErrorTrackingIssue.objects.create(id=self.issue_id, team=self.team, name="TypeError")
        observed_filter_groups: list[dict[str, object] | None] = []

        def calculate_issue(runner: ErrorTrackingQueryRunner) -> FakeQueryResponse:
            observed_filter_groups.append(
                runner.query.filterGroup.model_dump(mode="json") if runner.query.filterGroup else None
            )
            return FakeQueryResponse(
                {
                    "results": [
                        {"id": self.issue_id, "name": "TypeError", "description": "Cannot read", "status": "active"}
                    ]
                }
            )

        def calculate_event(_runner: object) -> FakeQueryResponse:
            return FakeQueryResponse({"columns": [], "results": []})

        with (
            patch(
                "products.error_tracking.backend.facade.queries.ErrorTrackingQueryRunner.calculate",
                calculate_issue,
            ),
            patch(
                "products.error_tracking.backend.presentation.views.query.EventsQueryRunner.calculate", calculate_event
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issue",
                data={"issueId": self.issue_id},
                format="json",
            )

        assert response.status_code == 200
        assert observed_filter_groups == [None]

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_returns_impact_top_frame_and_releases(self) -> None:
        # In the current trend half, so only the merged fingerprint keeps trend from reading new.
        first_seen = datetime(2026, 4, 24, 6, tzinfo=UTC)
        merged_first_seen = datetime(2026, 4, 1, 8, tzinfo=UTC)
        issue = ErrorTrackingIssue.objects.create(id=self.issue_id, team=self.team, name="TypeError")
        for fingerprint, fingerprint_first_seen in [
            (self.fingerprint, first_seen),
            ("merged-fingerprint", merged_first_seen),
        ]:
            created = ErrorTrackingIssueFingerprintV2.objects.create(
                team=self.team, issue=issue, fingerprint=fingerprint
            )
            # The model sets first_seen on create, so overwrite it the way cymbal writes it: the first event's timestamp.
            ErrorTrackingIssueFingerprintV2.objects.filter(id=created.id).update(first_seen=fingerprint_first_seen)
        # Sync once: under the frozen clock a second sync gets the same ReplacingMergeTree version.
        sync_issues_to_clickhouse(issue_ids=[issue.id], team_id=self.team.pk)
        # A fingerprint merged in from an older issue, with no events in the date range.
        source_issue_id = "01936e7f-d7ff-7314-b2d4-7627981e34f1"
        self.create_exception_event(
            issue_id=source_issue_id,
            fingerprint="merged-fingerprint",
            timestamp=merged_first_seen,
            properties={"$exception_release": {"id": "release-id-1", "version": "2026.04.01"}},
        )
        # Arrived after the fingerprint was created, but happened first.
        self.create_exception_event(
            issue_id=source_issue_id,
            fingerprint="merged-fingerprint",
            timestamp=merged_first_seen - timedelta(hours=2),
            properties={
                "$exception_release": {
                    "id": "release-id-0",
                    "version": "2026.03.31",
                    "project": "posthog-js",
                    "timestamp": "2026-03-31T09:00:00Z",
                }
            },
        )
        self.create_exception_event(
            properties={
                "$exception_list": [
                    {
                        "type": "TypeError",
                        "value": "Cannot read properties of undefined",
                        "stacktrace": {
                            "frames": [
                                {
                                    "function": "vendorLoad",
                                    "filename": "https://cdn.example.test/vendor.js",
                                    "lineno": 12,
                                    "colno": 3,
                                    "in_app": False,
                                },
                                {
                                    "function": "loadIssue",
                                    "filename": "https://example.test/app.js",
                                    "lineno": 42,
                                    "colno": 9,
                                    "in_app": True,
                                },
                            ]
                        },
                    }
                ],
                "$exception_release": {
                    "id": "release-id-1",
                    "version": "2026.04.24",
                    "project": "posthog-js",
                    "timestamp": "2026-04-24T10:00:00Z",
                    "metadata": {"git": {"commit_id": "commit-123", "branch": "main"}},
                },
            }
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id, "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"}},
            format="json",
        )

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == self.issue_id
        assert data["impact"] == {"occurrences": 1, "users": 1, "sessions": 0}
        assert data["top_in_app_frame"] == {
            "function": "loadIssue",
            "source": "https://example.test/app.js",
            "line": 42,
            "column": 9,
            "in_app": True,
        }
        assert data["latest_release"]["version"] == "2026.04.24"
        assert data["latest_release"]["commit_id"] == "commit-123"
        assert data["first_seen"] == "2026-04-24T06:00:00Z"
        assert data["trend"] == {
            "direction": "increasing",
            "current_occurrences": 1,
            "previous_occurrences": 0,
            "previous_from": "2026-04-23T00:00:00+00:00",
            "previous_to": "2026-04-24T00:00:00+00:00",
            "current_from": "2026-04-24T00:00:00+00:00",
        }
        assert data["first_release"] == {
            "version": "2026.03.31",
            "project": "posthog-js",
            "timestamp": "2026-03-31T09:00:00Z",
        }

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_counts_the_in_app_frames_that_miss_symbols(self) -> None:
        def frame(contents: dict[str, object], *, resolved: bool = False) -> dict[str, object]:
            stored = ErrorTrackingStackFrame.objects.create(
                team=self.team, raw_id=str(uuid4()), contents={"lang": "javascript", **contents}, resolved=resolved
            )
            return {"raw_id": f"{stored.raw_id}/{stored.part}", "resolved": resolved, **stored.contents}

        chunk_not_uploaded = frame(
            {"resolve_failure": "No sourcemap uploaded for chunk id: 0f1e2d", "column": 4321, "in_app": True}
        )
        frames = [
            frame({"resolve_failure": "No sourcemap uploaded for chunk id: 9a8b", "column": 7, "in_app": False}),
            frame({"resolve_failure": "Request timed out while fetching: https://example.com/a.js", "in_app": True}),
            frame(
                {"resolve_failure": "Could not find sourcemap for source url: https://example.com/b.js", "in_app": True}
            ),
            frame({"resolve_failure": "HTTP error 404 while fetching: https://example.com/c.js", "in_app": True}),
            frame(
                {
                    "resolve_failure": "HTTP error 404 while fetching: https://example.com/d.js",
                    "in_app": True,
                    "junk_drawer": {"raw_frame": {"chunk_id": "7c3d"}},
                }
            ),
            frame({"resolved_name": "main", "line": 3, "in_app": True}, resolved=True),
            chunk_not_uploaded,
            chunk_not_uploaded,
            *[
                {"resolved_name": f"handler_{index}", "in_app": True, "resolved": True}
                for index in range(MAX_STACK_FRAMES)
            ],
        ]
        self.create_issue()
        self.create_exception_event(
            properties={
                "$exception_list": [{"type": "TypeError", "stacktrace": {"type": "resolved", "frames": frames}}]
            }
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id},
            format="json",
        )

        assert response.status_code == 200
        assert response.json()["missing_symbols"] == {
            "frames": 5,
            "in_app_frames": 7 + MAX_STACK_FRAMES,
            "reasons": [
                {"reason": "chunk_not_uploaded", "platform": "javascript", "frames": 3},
                {"reason": "no_source_map_linked", "platform": "javascript", "frames": 1},
                {"reason": "file_not_reachable", "platform": "javascript", "frames": 1},
            ],
        }

    @parameterized.expand(
        [
            (3, [0, 1, 1, 2], "2026-04-22T12:00:00+00:00"),
            (101, [16, 42, 58, 84], "2026-04-22T11:59:59.968000+00:00"),
            (199, [33, 82, 116, 165], "2026-04-22T11:59:59.944000+00:00"),
            (200, [33, 83, 116, 166], "2026-04-22T12:00:00+00:00"),
        ]
    )
    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_trend_splits_volume_resolution_at_the_midpoint(
        self, resolution: int, occupied_buckets: list[int], current_from: str
    ) -> None:
        self.create_issue()
        for timestamp in [
            "2026-04-21T12:00:00Z",
            "2026-04-22T06:00:00Z",
            "2026-04-22T18:00:00Z",
            "2026-04-23T12:00:00Z",
        ]:
            self.create_exception_event(timestamp=datetime.fromisoformat(timestamp))
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={
                "issueId": self.issue_id,
                "dateRange": {"date_from": "2026-04-21T00:00:00Z", "date_to": "2026-04-24T00:00:00Z"},
                "includeSparkline": True,
                "volumeResolution": resolution,
            },
            format="json",
        )

        assert response.status_code == 200
        data = response.json()
        assert data["sparkline"] == [occupied_buckets.count(index) for index in range(resolution)]
        assert data["trend"]["previous_occurrences"] == 2
        assert data["trend"]["current_occurrences"] == 2
        assert data["trend"]["current_from"] == current_from

    @parameterized.expand(
        [
            ("context_query", "EventsQueryRunner", "top_in_app_frame"),
            ("summary_read", "summaries_facade.read_issue_summary", "summary"),
            ("external_issues", "facade_api.list_issue_external_references", "external_issues"),
            ("missing_symbols", "recommendations_facade.find_frames_missing_symbols", "missing_symbols"),
        ]
    )
    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_returns_the_issue_when_an_optional_lookup_fails(
        self, _name: str, failing: str, missing_key: str
    ) -> None:
        self.create_issue()
        unresolved_frame = {"raw_id": "0f1e2d/0", "resolved": False, "in_app": True, "lang": "javascript"}
        self.create_exception_event(
            properties={"$exception_list": [{"type": "TypeError", "stacktrace": {"frames": [unresolved_frame]}}]}
        )
        flush_persons_and_events()

        with patch(
            f"products.error_tracking.backend.presentation.views.query.{failing}", side_effect=RuntimeError("boom")
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issue",
                data={"issueId": self.issue_id, "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"}},
                format="json",
            )

        assert response.status_code == 200
        assert response.json()["id"] == self.issue_id
        assert missing_key not in response.json()

    @parameterized.expand([("with_events", True), ("without_events", False)])
    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_returns_only_this_issues_linked_work(self, _name: str, has_events: bool) -> None:
        issue = self.create_issue()
        other_issue = self.create_issue(issue_id="01936e80-7e11-7fd1-b0d1-f6f90c9b42bb", fingerprint="other")
        integration = Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.JIRA.value,
            integration_id="cloud-id",
            config={"site_url": "https://example.atlassian.net"},
            sensitive_config={"access_token": "access-token"},
        )
        reference = ErrorTrackingExternalReference.objects.create(
            issue=issue, integration=integration, external_context={"key": "ENG-1", "title": "Checkout TypeError"}
        )
        ErrorTrackingExternalReference.objects.create(
            issue=other_issue, integration=integration, external_context={"key": "ENG-2", "title": "Other"}
        )
        if has_events:
            self.create_exception_event()
            flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id},
            format="json",
        )

        assert response.status_code == 200
        assert response.json()["external_issues"] == [
            {
                "id": str(reference.id),
                "integration": {"id": integration.id, "kind": "jira", "display_name": integration.display_name},
                "external_url": "https://example.atlassian.net/browse/ENG-1",
                "external_id": "ENG-1",
                "title": "Checkout TypeError",
            }
        ]

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_distinguishes_missing_issue_from_empty_date_range(self) -> None:
        self.create_issue(severity=ErrorTrackingIssue.Severity.HIGH)

        empty_range_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={
                "issueId": self.issue_id,
                "dateRange": {"date_from": "2026-04-23T00:00:00Z", "date_to": "2026-04-23T01:00:00Z"},
            },
            format="json",
        )
        missing_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": "00000000-0000-0000-0000-000000000000"},
            format="json",
        )

        assert empty_range_response.status_code == 200
        assert empty_range_response.json()["impact"] == {}
        assert empty_range_response.json()["severity"] == "high"
        assert missing_response.status_code == 404

    def test_issue_events_returns_404_for_foreign_issue(self) -> None:
        other_team = self.create_team_with_organization(organization=self.organization)
        other_issue = ErrorTrackingIssue.objects.create(
            id="01936e80-7e11-7fd1-b0d1-f6f90c9b42bb", team=other_team, name="Other team issue"
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={"issueId": str(other_issue.id)},
            format="json",
        )

        assert response.status_code == 404

    @parameterized.expand(
        [
            (
                "issue",
                True,
                ErrorTrackingIssue.Severity.HIGH,
                {"includeSparkline": True},
                {
                    "include_breakdown": False,
                    "include_sparkline": True,
                    "summary_status": "unavailable",
                    "missing_symbols_frames": 0,
                    "issue_created_at": "2026-04-01T00:00:00+00:00",
                    "issue_severity": "high",
                },
            ),
            (
                "issue",
                False,
                None,
                {"includeSparkline": True},
                {
                    "include_breakdown": False,
                    "include_sparkline": True,
                    "summary_status": "unavailable",
                    "missing_symbols_frames": None,
                    "issue_created_at": "2026-04-01T00:00:00+00:00",
                    "issue_severity": None,
                },
            ),
            (
                "issue_events",
                True,
                ErrorTrackingIssue.Severity.HIGH,
                {},
                {"issue_created_at": "2026-04-01T00:00:00+00:00", "issue_severity": "high"},
            ),
        ]
    )
    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_reads_capture_an_event_for_existing_issues_only(
        self,
        endpoint: str,
        has_exceptions: bool,
        severity: str | None,
        extra_body: dict[str, object],
        expected_properties: dict[str, object],
    ) -> None:
        self.create_issue(severity=severity)
        ErrorTrackingIssue.objects.filter(id=self.issue_id).update(created_at=datetime(2026, 4, 1, tzinfo=UTC))
        if has_exceptions:
            self.create_exception_event()
            flush_persons_and_events()
        token = self.create_personal_api_key_with_scopes(["error_tracking:read"])

        with patch("posthog.event_usage.posthoganalytics.capture") as mock_capture:
            found = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/{endpoint}",
                data={"issueId": self.issue_id, **extra_body},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            missing = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/{endpoint}",
                data={"issueId": "00000000-0000-0000-0000-000000000000", **extra_body},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )

        assert found.status_code == 200
        assert missing.status_code == 404
        read_events = [
            call.kwargs["properties"]
            for call in mock_capture.call_args_list
            if call.kwargs.get("event") == "error_tracking_issue_read"
        ]
        assert read_events == [
            {
                **read_events[0],
                "issue_id": self.issue_id,
                "endpoint": endpoint,
                "access_method": "personal_api_key",
                **expected_properties,
            }
        ]
        if endpoint == "issue":
            assert isinstance(read_events[0]["facts_ms"], int)
            assert isinstance(read_events[0]["summary_wait_ms"], int)

    @parameterized.expand(SUMMARY_STATES)
    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_returns_the_summary(
        self,
        name: str,
        flag: bool,
        readable: bool,
        approved: bool,
        setting: bool,
        stored: bool,
        expected_status: str,
        expected_reason: str | None,
    ) -> None:
        self.create_issue()
        self.create_exception_event()
        flush_persons_and_events()

        with (
            summary_state(
                self, self.issue_id, flag=flag, readable=readable, approved=approved, setting=setting, stored=stored
            ),
            patch("posthog.event_usage.posthoganalytics.capture") as mock_capture,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issue",
                data={"issueId": self.issue_id},
                format="json",
            )

        assert response.status_code == 200
        body = response.json()
        assert body["impact"]["occurrences"] == 1
        assert body["summary_status"] == expected_status
        assert body.get("summary_reason") == expected_reason
        expected_summary = (
            {**STORED_CONTENT, "generated_at": "2026-10-20T12:00:00+00:00"} if expected_status == "ready" else None
        )
        assert body.get("summary") == expected_summary
        assert not lock_held(self.team.id, self.issue_id)
        [read_event] = [
            call.kwargs["properties"]
            for call in mock_capture.call_args_list
            if call.kwargs.get("event") == "error_tracking_issue_read"
        ]
        assert (read_event["summary_status"], read_event["summary_reason"]) == (expected_status, expected_reason)

    def test_issue_read_succeeds_when_capture_fails(self) -> None:
        self.create_issue()

        with patch("posthog.event_usage.posthoganalytics.capture", side_effect=RuntimeError("capture down")):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issue",
                data={"issueId": self.issue_id},
                format="json",
            )

        assert response.status_code == 200

    def test_issue_events_tags_clickhouse_queries(self) -> None:
        self.create_issue()
        observed_tags: list[tuple[object, object]] = []

        def calculate(_runner: object) -> FakeQueryResponse:
            tags = get_query_tags()
            observed_tags.append((tags.product, tags.feature))
            return FakeQueryResponse({"columns": [], "results": [], "hasMore": False, "limit": 1, "offset": 0})

        with patch("products.error_tracking.backend.presentation.views.query.EventsQueryRunner.calculate", calculate):
            response = self.client.post(
                f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
                data={"issueId": self.issue_id},
                format="json",
            )

        assert response.status_code == 200
        assert observed_tags == [(Product.ERROR_TRACKING, Feature.QUERY)]

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_events_matches_by_fingerprint(self) -> None:
        self.create_issue()
        self.create_exception_event(
            issue_id="01936e80-45e5-70bd-baa1-bf2f2ca4c532",
            properties={"$session_id": "session-id-1"},
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={"issueId": self.issue_id, "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"}},
            format="json",
        )

        assert response.status_code == 200
        assert response.json()["results"][0]["properties"]["$session_id"] == "session-id-1"

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_events_matches_events_without_issue_id(self) -> None:
        self.create_issue()
        self.create_exception_event(include_issue_id=False, properties={"$session_id": "session-id-1"})
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={"issueId": self.issue_id, "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"}},
            format="json",
        )

        assert response.status_code == 200
        assert response.json()["results"][0]["properties"]["$session_id"] == "session-id-1"

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_events_without_fingerprints_returns_empty(self) -> None:
        ErrorTrackingIssue.objects.create(id=self.issue_id, team=self.team, name="TypeError")

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={"issueId": self.issue_id, "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"}},
            format="json",
        )

        assert response.status_code == 200
        assert response.json() == {"results": [], "hasMore": False, "limit": 1, "offset": 0}

    def test_issue_events_honors_user_property_access(self) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        property_definition = PropertyDefinition.objects.create(
            team=self.team,
            name="$referrer",
            type=PropertyDefinition.Type.EVENT,
        )
        upsert_property_access_control(
            team_id=self.team.id,
            created_by_id=self.user.id,
            input=UpsertPropertyAccessControlInput(
                property_definition_id=str(property_definition.id),
                access_level=PropertyAccessLevel.NONE,
                organization_member_id=self.organization_membership.id,
            ),
        )
        self.create_issue()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={"issueId": self.issue_id, "include": ["navigation"]},
            format="json",
        )

        assert response.status_code == 400
        assert "Access to property '$referrer' is restricted" in str(response.json())

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_omits_breakdown_by_default(self) -> None:
        self.create_issue()
        self.create_exception_event(properties={"$current_url": "https://example.test/checkout"})
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id},
            format="json",
        )

        assert response.status_code == 200
        assert "breakdown" not in response.json()

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_breakdown_aggregates_matching_events(self) -> None:
        self.create_issue()
        for pathname, session_id, lib in [
            ("/checkout", "session-id-1", "web"),
            ("/checkout", "session-id-1", "web"),
            ("/cart", "session-id-2", "web"),
            ("/cart", "", "posthog-python"),
            ("/cart", "", "posthog-python"),
        ]:
            self.create_exception_event(
                properties={
                    "$pathname": pathname,
                    "$current_url": f"https://example.test{pathname}",
                    "$session_id": session_id,
                    "$browser": "Chrome",
                    "$lib": lib,
                }
            )
        self.create_exception_event(
            issue_id="01936e7f-d7ff-7314-b2d4-7627981e34f1",
            fingerprint="other-fingerprint",
            properties={"$current_url": "https://example.test/other"},
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id, "includeBreakdown": True},
            format="json",
        )

        assert response.status_code == 200
        breakdown = response.json()["breakdown"]
        assert breakdown["occurrences"] == 5
        assert breakdown["range_limited"] is False
        # Sessions with the most events first; events without a session are not a session.
        assert breakdown["sample_session_ids"] == ["session-id-1", "session-id-2"]
        top_values = breakdown["top_values"]
        assert top_values["path"] == [{"value": "/cart", "count": 3}, {"value": "/checkout", "count": 2}]
        assert top_values["browser"] == [{"value": "Chrome", "count": 5}]
        assert top_values["library"] == [{"value": "web", "count": 3}, {"value": "posthog-python", "count": 2}]
        # The URL repeats the path here, and no event has an OS or a screen name.
        assert set(top_values) == {"path", "browser", "library"}

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_breakdown_keeps_empty_values_out_of_top_values(self) -> None:
        self.create_issue()
        for index in range(ISSUE_BREAKDOWN_TOP_VALUES):
            self.create_exception_event(properties={"$pathname": f"/page-{index}"})
        # More events have an empty or no path than have any single real path, so a missing value would take a
        # slot if the query ranked it and the response kept it.
        for _ in range(ISSUE_BREAKDOWN_TOP_VALUES):
            self.create_exception_event(properties={"$pathname": ""})
            self.create_exception_event()
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id, "includeBreakdown": True},
            format="json",
        )

        assert response.status_code == 200
        paths = [item["value"] for item in response.json()["breakdown"]["top_values"]["path"]]
        assert sorted(paths) == sorted(f"/page-{index}" for index in range(ISSUE_BREAKDOWN_TOP_VALUES))

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_detail_breakdown_masks_restricted_properties(self) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        property_definition = PropertyDefinition.objects.create(
            team=self.team, name="$pathname", type=PropertyDefinition.Type.EVENT
        )
        upsert_property_access_control(
            team_id=self.team.id,
            created_by_id=self.user.id,
            input=UpsertPropertyAccessControlInput(
                property_definition_id=str(property_definition.id),
                access_level=PropertyAccessLevel.NONE,
                organization_member_id=self.organization_membership.id,
            ),
        )
        self.create_issue()
        self.create_exception_event(properties={"$pathname": "/checkout", "$browser": "Chrome"})
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue",
            data={"issueId": self.issue_id, "includeBreakdown": True},
            format="json",
        )

        assert response.status_code == 200
        top_values = response.json()["breakdown"]["top_values"]
        assert "path" not in top_values
        assert "/checkout" not in str(response.json())
        assert top_values["browser"] == [{"value": "Chrome", "count": 1}]

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_events_returns_plural_exception_arrays_and_truncates_summary_text(self) -> None:
        long_text = "x" * 1200
        self.create_issue()
        self.create_exception_event(
            properties={
                "$session_id": "session-id-1",
                "$exception_values": [long_text],
                "$exception_list": [{"type": "TypeError", "value": long_text, "stacktrace": {"frames": []}}],
            }
        )
        flush_persons_and_events()

        summary_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={"issueId": self.issue_id, "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"}},
            format="json",
        )
        assert summary_response.status_code == 200
        summary_event = summary_response.json()["results"][0]
        assert summary_event["properties"]["$exception_types"] == ["TypeError"]
        assert "[truncated from 1200 chars]" in summary_event["properties"]["$exception_values"][0]
        assert "[truncated from 1200 chars]" in summary_event["properties"]["$exception_list"][0]["value"]
        assert summary_event["properties"]["$session_id"] == "session-id-1"

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_events_returns_a_repeated_stack_trace_once(self) -> None:
        self.create_issue()
        exception_list = [
            {
                "type": "TypeError",
                "value": "Cannot read properties of undefined",
                "stacktrace": {"frames": [{"mangled_name": "submitOrder", "line": 42, "in_app": True}]},
            }
        ]
        for _ in range(2):
            self.create_exception_event(properties={"$exception_list": exception_list})
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={
                "issueId": self.issue_id,
                "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"},
                "include": ["stacktrace"],
                "limit": 2,
            },
            format="json",
        )

        assert response.status_code == 200
        first, second = response.json()["results"]
        assert first["properties"]["$exception_list"][0]["stacktrace"]["frames"][0]["line"] == 42
        assert second["properties"]["$exception_list"][0]["stacktrace"] == {
            "same_as_event": first["uuid"],
            "same_as_exception": 0,
        }

    @time_machine.travel("2026-04-24T12:00:00Z", tick=False)
    def test_issue_events_returns_only_requested_context_groups(self) -> None:
        self.create_issue()
        self.create_exception_event(
            properties={
                "$lib": "posthog-js",
                "$current_url": "https://example.test/checkout",
                "$exception_level": "error",
                "$exception_handled": False,
                "$exception_release": {"id": "release-id", "version": "2026.04.24"},
                "$cymbal_errors": ["source map unavailable"],
                "$trace_id": "00000000000000000000000000000123",
                "$span_id": "0000000000000456",
                "$ai_trace_id": "ai-trace-id",
                "$ai_span_id": "ai-span-id",
                "$exception_list": [
                    {
                        "type": "TypeError",
                        "value": "Cannot read properties of undefined",
                        "stacktrace": {
                            "frames": [
                                {
                                    "mangled_name": "submitOrder",
                                    "source": "src/checkout.ts",
                                    "line": 42,
                                    "in_app": True,
                                    "code_variables": {"order": {"customer": None, "total": 42}},
                                }
                            ]
                        },
                    }
                ],
            }
        )
        flush_persons_and_events()

        stack_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={
                "issueId": self.issue_id,
                "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"},
                "include": ["stacktrace"],
            },
            format="json",
        )
        variables_response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/query/issue_events",
            data={
                "issueId": self.issue_id,
                "dateRange": {"date_from": "-1d", "date_to": "2026-04-25T00:00:00Z"},
                "include": ["exception", "code_variables", "release", "correlation", "diagnostics"],
            },
            format="json",
        )

        assert stack_response.status_code == 200
        assert variables_response.status_code == 200
        stack_properties = stack_response.json()["results"][0]["properties"]
        variables_properties = variables_response.json()["results"][0]["properties"]
        stack_frame = stack_properties["$exception_list"][0]["stacktrace"]["frames"][0]
        variables_frame = variables_properties["$exception_list"][0]["stacktrace"]["frames"][0]
        assert "code_variables" not in stack_frame
        assert variables_frame["code_variables"] == {"order": {"customer": None, "total": 42}}
        assert variables_properties["$exception_level"] == "error"
        assert variables_properties["$exception_handled"] is False
        assert variables_properties["$exception_release"] == {"id": "release-id", "version": "2026.04.24"}
        assert variables_properties["$cymbal_errors"] == ["source map unavailable"]
        assert variables_properties["$trace_id"] == "00000000000000000000000000000123"
        assert variables_properties["$span_id"] == "0000000000000456"
        assert variables_properties["$ai_trace_id"] == "ai-trace-id"
        assert variables_properties["$ai_span_id"] == "ai-span-id"
        assert "$exception_issue_id" not in variables_properties
        assert "$lib" not in variables_properties
        assert "$current_url" not in variables_properties

    # The runner's access check reads the token owner's RBAC, not the token's granted scopes, so a
    # kind registered on the generic query endpoint without a _QUERY_KIND_SCOPES entry is reachable
    # by any token holding only query:read.
    @parameterized.expand(
        [
            (["query:read"], 403),
            (["error_tracking:read"], 403),
            (["query:read", "error_tracking:read"], 200),
        ]
    )
    def test_releases_query_needs_both_scopes(self, scopes: list[str], expected_status: int) -> None:
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="test", user=self.user, secure_value=hash_key_value(value), scopes=scopes)

        response = self.client.post(
            f"/api/projects/{self.team.pk}/query/",
            {"query": {"kind": "ErrorTrackingReleasesQuery", "issueId": self.issue_id}},
            HTTP_AUTHORIZATION=f"Bearer {value}",
        )

        assert response.status_code == expected_status, response.json()
