import contextlib
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import time_machine
from unittest import mock

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.google_admob._config import GoogleAdMobSourceConfig
from products.warehouse_sources.sources.google_admob.google_admob import (
    AdMobReportTooLargeError,
    AdMobResumeConfig,
    account_name,
    shape_report_row,
    validate_credentials,
)
from products.warehouse_sources.sources.google_admob.settings import (
    AD_UNITS,
    ADMOB_REPORTS,
    APPS,
    MEDIATION_REPORT,
    NETWORK_REPORT,
    REPORT_ROW_BUDGET,
)
from products.warehouse_sources.sources.google_admob.source import GoogleAdMobSource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    route,
    scripted_network,
)

SOURCE_MODULE = "products.warehouse_sources.sources.google_admob.source"
TRANSPORT_MODULE = "products.warehouse_sources.sources.google_admob.google_admob"
FROZEN_NOW = "2026-03-15T12:00:00Z"
PUBLISHER_ID = "pub-1234567890"
ACCOUNT_PATH = f"/v1/accounts/{PUBLISHER_ID}"

# Google's error envelope, as the AdMob API sends it.
UNAUTHENTICATED_BODY = {
    "error": {
        "code": 401,
        "message": "Request had invalid authentication credentials. Expected OAuth 2 access token, login cookie or "
        "other valid authentication credential.",
        "status": "UNAUTHENTICATED",
    }
}
PERMISSION_DENIED_BODY = {
    "error": {"code": 403, "message": "The caller does not have permission", "status": "PERMISSION_DENIED"}
}
NOT_FOUND_BODY = {"error": {"code": 404, "message": "Requested entity was not found.", "status": "NOT_FOUND"}}
DEADLINE_EXCEEDED_BODY = {"error": {"code": 504, "message": "Deadline exceeded.", "status": "DEADLINE_EXCEEDED"}}
INTERNAL_BODY = {"error": {"code": 500, "message": "Internal error encountered.", "status": "INTERNAL"}}


@contextlib.contextmanager
def _connected_account() -> Iterator[None]:
    integration = mock.MagicMock()
    integration.kind = "google-admob"
    integration.access_token = "access-token"
    integration.errors = ""
    oauth = mock.MagicMock()
    oauth.access_token_expired.return_value = False
    oauth.refresh_access_token.return_value = mock.MagicMock(access_token="fresh-token", errors="")
    with (
        mock.patch.object(GoogleAdMobSource, "get_oauth_integration", return_value=integration),
        mock.patch(f"{SOURCE_MODULE}.OauthIntegration", return_value=oauth),
    ):
        yield


def _driver(start_date: str | None = None) -> SourceDriver:
    config = GoogleAdMobSourceConfig(publisher_id=PUBLISHER_ID, google_admob_integration_id=1, start_date=start_date)
    return SourceDriver(GoogleAdMobSource(), config)


def _account() -> ScriptedResponse:
    return ScriptedResponse(
        json={
            "name": f"accounts/{PUBLISHER_ID}",
            "publisherId": PUBLISHER_ID,
            "reportingTimeZone": "America/Los_Angeles",
            "currencyCode": "EUR",
        }
    )


def _network_row(day: str, ad_unit: str = "ca-app-pub-1234567890/111") -> dict[str, Any]:
    return {
        "row": {
            "dimensionValues": {
                "DATE": {"value": day},
                "APP": {"value": "ca-app-pub-1234567890~222", "displayLabel": "Puzzle game"},
                "AD_UNIT": {"value": ad_unit, "displayLabel": "Home banner"},
                "COUNTRY": {"value": "US"},
                "FORMAT": {"value": "BANNER"},
                "PLATFORM": {"value": "Android"},
            },
            "metricValues": {
                "AD_REQUESTS": {"integerValue": "1000"},
                "CLICKS": {"integerValue": "12"},
                "ESTIMATED_EARNINGS": {"microsValue": "6500000"},
                "IMPRESSIONS": {"integerValue": "900"},
                "IMPRESSION_CTR": {"doubleValue": 0.0133},
                "IMPRESSION_RPM": {"microsValue": "7222222"},
                "MATCHED_REQUESTS": {"integerValue": "950"},
                "MATCH_RATE": {"doubleValue": 0.95},
                "SHOW_RATE": {"doubleValue": 0.947},
            },
        }
    }


def _report(*rows: dict[str, Any], matching: int | None = None) -> ScriptedResponse:
    return ScriptedResponse(
        json=[
            {"header": {"reportingTimeZone": "America/Los_Angeles"}},
            *rows,
            {"footer": {"matchingRowCount": str(len(rows) if matching is None else matching)}},
        ]
    )


def _report_script(report_answer: Any) -> Any:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.method == "GET" and request.path == ACCOUNT_PATH:
            return _account()
        return report_answer(request) if callable(report_answer) else report_answer

    return respond


def _date_ranges(requests: list[RecordedRequest]) -> list[tuple[str, str]]:
    ranges = []
    for request in requests:
        if request.method != "POST":
            continue
        date_range = request.json()["reportSpec"]["dateRange"]
        start, end = date_range["startDate"], date_range["endDate"]
        ranges.append(
            (
                f"{start['year']:04d}-{start['month']:02d}-{start['day']:02d}",
                f"{end['year']:04d}-{end['month']:02d}-{end['day']:02d}",
            )
        )
    return ranges


class TestAccountName:
    @parameterized.expand(
        [
            ("bare_id", "pub-123", "accounts/pub-123"),
            ("resource_name", "accounts/pub-123", "accounts/pub-123"),
            ("padded", "  pub-123/ ", "accounts/pub-123"),
        ]
    )
    def test_builds_resource_name(self, _name: str, publisher_id: str, expected: str) -> None:
        assert account_name(publisher_id) == expected


class TestShapeReportRow:
    def test_flattens_dimensions_labels_and_typed_metrics(self) -> None:
        row = shape_report_row(_network_row("20260301")["row"], ADMOB_REPORTS[NETWORK_REPORT], "EUR")

        assert row == {
            "date": datetime(2026, 3, 1, tzinfo=UTC),
            "app": "ca-app-pub-1234567890~222",
            "app_name": "Puzzle game",
            "ad_unit": "ca-app-pub-1234567890/111",
            "ad_unit_name": "Home banner",
            "country": "US",
            "format": "BANNER",
            "platform": "Android",
            "ad_requests": 1000,
            "clicks": 12,
            "estimated_earnings": 6.5,
            "estimated_earnings_micros": 6_500_000,
            "impressions": 900,
            "impression_ctr": 0.0133,
            "impression_rpm": 7.222222,
            "impression_rpm_micros": 7_222_222,
            "matched_requests": 950,
            "match_rate": 0.95,
            "show_rate": 0.947,
            "currency_code": "EUR",
        }

    def test_missing_values_keep_every_column(self) -> None:
        # AdMob leaves a metric out of the map when it has no value, and a dimension can be absent.
        row = shape_report_row(
            {"dimensionValues": {"DATE": {"value": "20260301"}}, "metricValues": {}},
            ADMOB_REPORTS[MEDIATION_REPORT],
            None,
        )

        assert row["ad_source"] == ""
        assert row["ad_source_name"] is None
        assert row["mediation_group"] == ""
        assert row["observed_ecpm"] is None
        assert row["observed_ecpm_micros"] is None
        assert row["clicks"] is None
        assert row["match_rate"] is None
        # Every primary key column is present and never null.
        assert all(row[key] is not None for key in ADMOB_REPORTS[MEDIATION_REPORT].primary_keys)


class TestReportSync:
    @pytest.fixture(autouse=True)
    def _frozen_clock(self) -> Iterator[None]:
        with time_machine.travel(FROZEN_NOW, tick=False):
            yield

    @pytest.fixture(autouse=True)
    def _account(self) -> Iterator[None]:
        with _connected_account():
            yield

    def test_walks_week_windows_up_to_yesterday(self) -> None:
        result = _driver(start_date="2026-02-28").run(NETWORK_REPORT, _report_script(_report(_network_row("20260301"))))

        assert result.raised is None
        assert _date_ranges(result.requests) == [
            ("2026-02-28", "2026-03-06"),
            ("2026-03-07", "2026-03-13"),
            ("2026-03-14", "2026-03-14"),
        ]
        assert result.requests[0].headers["authorization"] == "Bearer access-token"
        # Each window asks for no more rows than the memory budget allows.
        assert {r.json()["reportSpec"]["maxReportRows"] for r in result.requests if r.method == "POST"} == {
            REPORT_ROW_BUDGET
        }
        assert {row["currency_code"] for row in result.rows} == {"EUR"}
        # The cursor moves past a window only before the window's last batch is handed over.
        assert result.committed_states == [
            AdMobResumeConfig(next_start_date="2026-03-07", window_days=7),
            AdMobResumeConfig(next_start_date="2026-03-14", window_days=7),
            AdMobResumeConfig(next_start_date="2026-03-15", window_days=7),
        ]
        # The pipeline may still hold the last chunk when the generator ends, so only on_complete clears the cursor.
        assert result.final_state == AdMobResumeConfig(next_start_date="2026-03-15", window_days=7)
        assert result.completed_state is None

    @parameterized.expand(
        [
            ("incremental_uses_watermark", True, "2026-03-10", "2026-03-10"),
            ("incremental_without_watermark_uses_start_date", True, None, "2026-03-01"),
            ("full_refresh_ignores_watermark", False, "2026-03-10", "2026-03-01"),
            ("watermark_before_start_date_uses_start_date", True, "2026-02-01", "2026-03-01"),
        ]
    )
    def test_first_requested_day(
        self, _name: str, incremental: bool, watermark: str | None, expected_start: str
    ) -> None:
        result = _driver(start_date="2026-03-01").run(
            NETWORK_REPORT,
            _report_script(_report()),
            incremental_field="date",
            should_use_incremental_field=incremental,
            db_incremental_field_last_value=watermark,
        )

        assert result.raised is None
        assert _date_ranges(result.requests)[0][0] == expected_start

    def test_default_start_is_one_year_back(self) -> None:
        result = _driver().run(NETWORK_REPORT, _report_script(_report()))

        assert _date_ranges(result.requests)[0][0] == "2025-03-15"

    def test_watermark_older_than_the_first_sync_horizon_is_caught_up_from(self) -> None:
        result = _driver().run(
            NETWORK_REPORT,
            _report_script(_report()),
            incremental_field="date",
            should_use_incremental_field=True,
            db_incremental_field_last_value="2025-01-01",
        )

        assert _date_ranges(result.requests)[0][0] == "2025-01-01"

    @parameterized.expand(
        [
            ("full_response", lambda: _report(*[_network_row("20260312", str(i)) for i in range(8)])),
            ("dropped_connection", lambda: requests.ConnectionError("the report took too long")),
            ("read_timeout", lambda: requests.ReadTimeout("the report took too long")),
            ("deadline_exceeded", lambda: ScriptedResponse(status=504, json=DEADLINE_EXCEEDED_BODY)),
            ("internal_error", lambda: ScriptedResponse(status=500, json=INTERNAL_BODY)),
        ]
    )
    def test_multi_day_window_is_halved_and_grows_back(self, _name: str, failure: Any) -> None:
        def answer(request: RecordedRequest) -> Any:
            date_range = request.json()["reportSpec"]["dateRange"]
            if date_range["startDate"] != date_range["endDate"]:
                answer_or_error = failure()
                if isinstance(answer_or_error, BaseException):
                    raise answer_or_error
                return answer_or_error
            return _report(_network_row("20260312"))

        with mock.patch(f"{TRANSPORT_MODULE}.REPORT_ROW_BUDGET", 8):
            result = _driver(start_date="2026-03-12").run(NETWORK_REPORT, _report_script(answer))

        assert result.raised is None
        assert list(dict.fromkeys(_date_ranges(result.requests))) == [
            ("2026-03-12", "2026-03-14"),
            ("2026-03-12", "2026-03-12"),
            # A small window doubles again, up to the full window size.
            ("2026-03-13", "2026-03-14"),
            ("2026-03-13", "2026-03-13"),
            ("2026-03-14", "2026-03-14"),
        ]
        # Only the windows under the budget are kept.
        assert len(result.rows) == 3
        assert AdMobResumeConfig(next_start_date="2026-03-12", window_days=1) in result.saved_states

    @parameterized.expand(
        [
            ("dropped_connection", lambda: requests.ConnectionError("the report took too long")),
            ("read_timeout", lambda: requests.ReadTimeout("the report took too long")),
            ("deadline_exceeded", lambda: ScriptedResponse(status=504, json=DEADLINE_EXCEEDED_BODY)),
        ]
    )
    def test_day_too_slow_to_generate_is_split_by_app(self, _name: str, failure: Any) -> None:
        def answer(request: RecordedRequest) -> Any:
            spec = request.json()["reportSpec"]
            filters = {f["dimension"]: tuple(f["matchesAny"]["values"]) for f in spec.get("dimensionFilters", [])}
            if spec["dimensions"] == ["APP"]:
                return _report(*[{"row": {"dimensionValues": {"APP": {"value": app}}}} for app in ("app-a", "app-b")])
            if not filters:
                answer_or_error = failure()
                if isinstance(answer_or_error, BaseException):
                    raise answer_or_error
                return answer_or_error
            return _report(*[_network_row("20260314", app) for app in filters["APP"]])

        result = _driver(start_date="2026-03-14").run(NETWORK_REPORT, _report_script(answer))

        assert result.raised is None
        assert [row["ad_unit"] for row in result.rows] == ["app-a", "app-b"]
        assert result.committed_states == [
            AdMobResumeConfig(next_start_date="2026-03-14", window_days=7, rows_done=1, window_end="2026-03-14"),
            AdMobResumeConfig(next_start_date="2026-03-15", window_days=7),
        ]

    def test_split_value_no_filter_can_select_fails_rather_than_drop_rows(self) -> None:
        def answer(request: RecordedRequest) -> ScriptedResponse:
            spec = request.json()["reportSpec"]
            if spec["dimensions"] == ["APP"]:
                return _report(
                    {"row": {"dimensionValues": {"APP": {"value": "app-a"}}}}, {"row": {"dimensionValues": {}}}
                )
            if not spec.get("dimensionFilters"):
                return _report(*[_network_row("20260314", str(i)) for i in range(2)])
            return _report(_network_row("20260314", "app-a"))

        with mock.patch(f"{TRANSPORT_MODULE}.REPORT_ROW_BUDGET", 2):
            result = _driver(start_date="2026-03-14").run(NETWORK_REPORT, _report_script(answer))

        assert isinstance(result.raised, AdMobReportTooLargeError)
        assert "rows without a APP value" in str(result.raised)
        assert result.committed_states == []

    def test_matching_row_count_above_the_split_rows_is_not_an_error(self) -> None:
        def answer(request: RecordedRequest) -> ScriptedResponse:
            spec = request.json()["reportSpec"]
            if spec["dimensions"] == ["APP"]:
                return _report({"row": {"dimensionValues": {"APP": {"value": "app-a"}}}})
            if spec["dimensions"] == ["COUNTRY"]:
                return _report(*[{"row": {"dimensionValues": {"COUNTRY": {"value": c}}}} for c in ("FR", "US")])
            if not spec.get("dimensionFilters"):
                # AdMob documents that this count can differ from the rows it returns.
                return _report(*[_network_row("20260314", str(i)) for i in range(2)], matching=9)
            return _report(_network_row("20260314", spec["dimensionFilters"][-1]["matchesAny"]["values"][0]))

        with mock.patch(f"{TRANSPORT_MODULE}.REPORT_ROW_BUDGET", 2):
            result = _driver(start_date="2026-03-14").run(NETWORK_REPORT, _report_script(answer))

        assert result.raised is None
        assert [row["ad_unit"] for row in result.rows] == ["FR", "US"]

    def test_full_list_of_split_values_fails_rather_than_drop_values(self) -> None:
        def answer(request: RecordedRequest) -> ScriptedResponse:
            spec = request.json()["reportSpec"]
            if spec["dimensions"] == ["APP"]:
                return _report(*[{"row": {"dimensionValues": {"APP": {"value": f"app-{i}"}}}} for i in range(3)])
            return _report(*[_network_row("20260314", str(i)) for i in range(2)])

        with (
            mock.patch(f"{TRANSPORT_MODULE}.REPORT_ROW_BUDGET", 2),
            mock.patch(f"{TRANSPORT_MODULE}.ADMOB_MAX_REPORT_ROWS", 3),
        ):
            result = _driver(start_date="2026-03-14").run(NETWORK_REPORT, _report_script(answer))

        assert isinstance(result.raised, AdMobReportTooLargeError)

    def test_full_day_is_split_into_groups_sized_from_the_matching_count(self) -> None:
        matching: dict[tuple[str, ...] | None, int] = {None: 5, ("app-a", "app-b"): 2, ("app-c",): 2}

        def values(dimension: str, *names: str) -> ScriptedResponse:
            return _report(*[{"row": {"dimensionValues": {dimension: {"value": name}}}} for name in names])

        def answer(request: RecordedRequest) -> ScriptedResponse:
            spec = request.json()["reportSpec"]
            filters = {f["dimension"]: tuple(f["matchesAny"]["values"]) for f in spec.get("dimensionFilters", [])}
            if spec["dimensions"] == ["APP"]:
                return values("APP", "app-c", "app-a", "app-b")
            if spec["dimensions"] == ["COUNTRY"]:
                assert filters == {"APP": ("app-c",)}
                return values("COUNTRY", "US", "FR")
            if filters.get("APP") in matching and "COUNTRY" not in filters:
                rows = [_network_row("20260314", str(i)) for i in range(4)]
                return _report(*rows, matching=matching[filters.get("APP")])
            return _report(_network_row("20260314", f"{filters['APP'][0]}-{filters.get('COUNTRY', ('all',))[0]}"))

        with mock.patch(f"{TRANSPORT_MODULE}.REPORT_ROW_BUDGET", 4):
            result = _driver(start_date="2026-03-14").run(NETWORK_REPORT, _report_script(answer))

        assert result.raised is None
        report_filters = [
            [(f["dimension"], f["matchesAny"]["values"]) for f in r.json()["reportSpec"].get("dimensionFilters", [])]
            for r in result.requests
            if r.method == "POST" and len(r.json()["reportSpec"]["dimensions"]) > 1
        ]
        # 5 matching rows at 3 rows a slice make 2 groups; a group that is still full is cut again,
        # and a single app that is still full is split by country.
        assert report_filters == [
            [],
            [("APP", ["app-a", "app-b"])],
            [("APP", ["app-a"])],
            [("APP", ["app-b"])],
            [("APP", ["app-c"])],
            [("APP", ["app-c"]), ("COUNTRY", ["FR"])],
            [("APP", ["app-c"]), ("COUNTRY", ["US"])],
        ]
        assert [row["ad_unit"] for row in result.rows] == ["app-a-all", "app-b-all", "app-c-FR", "app-c-US"]

    @parameterized.expand(
        [
            ("busy_next_day", False, 8),
            ("quiet_next_day", True, 4),
        ]
    )
    def test_day_after_a_split_day_goes_straight_to_the_split(
        self, _name: str, quiet_next_day: bool, expected_rows: int
    ) -> None:
        def answer(request: RecordedRequest) -> ScriptedResponse:
            spec = request.json()["reportSpec"]
            if spec["dimensions"] == ["APP"]:
                if quiet_next_day and _date_ranges([request])[0] == ("2026-03-14", "2026-03-14"):
                    return _report()
                return _report(*[{"row": {"dimensionValues": {"APP": {"value": a}}}} for a in ("app-a", "app-b")])
            if not spec.get("dimensionFilters"):
                return _report(*[_network_row("20260313", str(i)) for i in range(4)], matching=5)
            app = spec["dimensionFilters"][0]["matchesAny"]["values"][0]
            return _report(*[_network_row("20260313", f"{app}-{i}") for i in range(2)])

        with mock.patch(f"{TRANSPORT_MODULE}.REPORT_ROW_BUDGET", 4):
            result = _driver(start_date="2026-03-13").run(NETWORK_REPORT, _report_script(answer))

        assert result.raised is None
        whole_day_requests = [
            _date_ranges([r])[0]
            for r in result.requests
            if r.method == "POST"
            and len(r.json()["reportSpec"]["dimensions"]) > 1
            and not r.json()["reportSpec"].get("dimensionFilters")
        ]
        assert whole_day_requests == [("2026-03-13", "2026-03-14"), ("2026-03-13", "2026-03-13")]
        assert len(result.rows) == expected_rows

    @parameterized.expand(
        [
            ("fits_the_admob_limit", 2, None),
            ("fills_the_admob_limit", 3, "cannot read it completely"),
        ]
    )
    def test_slice_that_cannot_be_split_is_read_with_the_admob_limit(
        self, _name: str, final_rows: int, error: str | None
    ) -> None:
        def answer(request: RecordedRequest) -> ScriptedResponse:
            spec = request.json()["reportSpec"]
            if len(spec["dimensions"]) == 1:
                dimension = spec["dimensions"][0]
                return _report({"row": {"dimensionValues": {dimension: {"value": "only"}}}})
            if spec["maxReportRows"] == 3:
                return _report(*[_network_row("20260314", str(i)) for i in range(final_rows)])
            return _report(*[_network_row("20260314", str(i)) for i in range(2)])

        with (
            mock.patch(f"{TRANSPORT_MODULE}.REPORT_ROW_BUDGET", 2),
            mock.patch(f"{TRANSPORT_MODULE}.ADMOB_MAX_REPORT_ROWS", 3),
        ):
            result = _driver(start_date="2026-03-14").run(NETWORK_REPORT, _report_script(answer))

        if error is None:
            assert result.raised is None
            assert len(result.rows) == final_rows
        else:
            assert error in str(result.raised)
            assert result.rows == []

    def test_large_window_is_yielded_in_chunks_with_the_cursor_staged_before_the_last(self) -> None:
        rows = [_network_row("20260314", str(i)) for i in range(5)]

        with mock.patch(f"{TRANSPORT_MODULE}.YIELD_CHUNK_ROWS", 2):
            result = _driver(start_date="2026-03-14").run(NETWORK_REPORT, _report_script(_report(*rows)))

        assert result.raised is None
        assert [len(item) for item in result.items] == [2, 2, 1]
        assert result.saved_states == [
            AdMobResumeConfig(next_start_date="2026-03-14", window_days=7, rows_done=2, window_end="2026-03-14"),
            AdMobResumeConfig(next_start_date="2026-03-14", window_days=7, rows_done=4, window_end="2026-03-14"),
            AdMobResumeConfig(next_start_date="2026-03-15", window_days=7),
        ]

    def test_resume_inside_a_window_skips_the_rows_already_handed_over(self) -> None:
        rows = [_network_row("20260314", ad_unit) for ad_unit in ("unit-3", "unit-0", "unit-4", "unit-1", "unit-2")]

        result = _driver(start_date="2026-03-01").run(
            NETWORK_REPORT,
            _report_script(_report(*rows)),
            resume_state=AdMobResumeConfig(
                next_start_date="2026-03-14", window_days=7, rows_done=3, window_end="2026-03-14"
            ),
        )

        assert result.raised is None
        assert _date_ranges(result.requests) == [("2026-03-14", "2026-03-14")]
        # The window's rows come back in one fixed order, so the skip drops exactly the rows written before.
        assert [row["ad_unit"] for row in result.rows] == ["unit-3", "unit-4"]

    def test_unknown_schema_fails_before_the_token_is_read_or_refreshed(self) -> None:
        with mock.patch.object(GoogleAdMobSource, "access_token") as access_token:
            result = _driver().run("not_a_table", [])

        assert "not_a_table" in str(result.raised)
        assert result.requests == []
        # Reading the token can refresh it through Google's token endpoint.
        access_token.assert_not_called()

    @parameterized.expand(
        [
            ("saved_window_size", 2, ("2026-03-01", "2026-03-02")),
            ("state_from_before_window_size", None, ("2026-03-01", "2026-03-07")),
        ]
    )
    def test_resumes_from_saved_state_instead_of_the_start_date(
        self, _name: str, window_days: int | None, first_range: tuple[str, str]
    ) -> None:
        result = _driver(start_date="2026-01-01").run(
            NETWORK_REPORT,
            _report_script(_report()),
            resume_state=AdMobResumeConfig(next_start_date="2026-03-01", window_days=window_days),
        )

        assert _date_ranges(result.requests)[0] == first_range

    def test_rejected_token_is_refreshed_once_mid_sync(self) -> None:
        answers = iter([ScriptedResponse(status=401, json=UNAUTHENTICATED_BODY), _report()])

        result = _driver(start_date="2026-03-14").run(NETWORK_REPORT, _report_script(lambda _r: next(answers)))

        assert result.raised is None
        posts = [r for r in result.requests if r.method == "POST"]
        assert [r.headers["authorization"] for r in posts] == ["Bearer access-token", "Bearer fresh-token"]

    @parameterized.expand(
        [
            ("forbidden", 403, PERMISSION_DENIED_BODY, "403 Client Error"),
            ("not_found", 404, NOT_FOUND_BODY, "404 Client Error"),
        ]
    )
    def test_report_errors_raise_with_the_status(self, _name: str, status: int, body: Any, fragment: str) -> None:
        result = _driver(start_date="2026-03-14").run(
            NETWORK_REPORT, _report_script(ScriptedResponse(status=status, json=body))
        )

        assert fragment in str(result.raised)
        assert "https://admob.googleapis.com" in str(result.raised)


class TestListSync:
    @pytest.fixture(autouse=True)
    def _account(self) -> Iterator[None]:
        with _connected_account():
            yield

    def test_apps_walks_pages_until_no_token(self) -> None:
        script = route(
            {
                f"{ACCOUNT_PATH}/apps": [
                    ScriptedResponse(
                        json={
                            "apps": [
                                {
                                    "name": f"accounts/{PUBLISHER_ID}/apps/1",
                                    "appId": "ca-app-pub-1234567890~1",
                                    "platform": "ANDROID",
                                    "manualAppInfo": {"displayName": "Puzzle game"},
                                    "linkedAppInfo": {"appStoreId": "com.example.puzzle", "displayName": "Puzzle"},
                                    "appApprovalState": "APPROVED",
                                }
                            ],
                            "nextPageToken": "page-2",
                        }
                    ),
                    ScriptedResponse(json={"apps": [{"appId": "ca-app-pub-1234567890~2", "platform": "IOS"}]}),
                ]
            }
        )

        result = _driver().run(APPS, script)

        assert result.raised is None
        assert result.params("pageToken") == [None, "page-2"]
        assert set(result.params("pageSize")) == {"10000"}
        assert result.rows[0] == {
            "name": f"accounts/{PUBLISHER_ID}/apps/1",
            "app_id": "ca-app-pub-1234567890~1",
            "platform": "ANDROID",
            "manual_app_info_display_name": "Puzzle game",
            "linked_app_info_app_store_id": "com.example.puzzle",
            "linked_app_info_display_name": "Puzzle",
            "app_approval_state": "APPROVED",
        }
        assert [row["app_id"] for row in result.rows] == ["ca-app-pub-1234567890~1", "ca-app-pub-1234567890~2"]
        assert result.response is not None
        assert result.response.primary_keys == ["app_id"]

    def test_ad_units_reads_the_ad_units_key(self) -> None:
        script = route(
            {
                f"{ACCOUNT_PATH}/adUnits": [
                    ScriptedResponse(
                        json={
                            "adUnits": [
                                {
                                    "adUnitId": "ca-app-pub-1234567890/111",
                                    "appId": "ca-app-pub-1234567890~1",
                                    "displayName": "Home banner",
                                    "adFormat": "BANNER",
                                    "adTypes": ["RICH_MEDIA", "VIDEO"],
                                }
                            ]
                        }
                    )
                ]
            }
        )

        result = _driver().run(AD_UNITS, script)

        assert result.raised is None
        assert result.rows == [
            {
                "ad_unit_id": "ca-app-pub-1234567890/111",
                "app_id": "ca-app-pub-1234567890~1",
                "display_name": "Home banner",
                "ad_format": "BANNER",
                "ad_types": ["RICH_MEDIA", "VIDEO"],
            }
        ]

    def test_empty_account_syncs_nothing(self) -> None:
        result = _driver().run(APPS, route({f"{ACCOUNT_PATH}/apps": [ScriptedResponse(json={})]}))

        assert result.raised is None
        assert result.rows == []


class TestValidateCredentials:
    @pytest.fixture(autouse=True)
    def _frozen_clock(self) -> Iterator[None]:
        with time_machine.travel(FROZEN_NOW, tick=False):
            yield

    def test_valid_credentials_read_the_account(self) -> None:
        with scripted_network([_account()]) as network:
            assert validate_credentials("access-token", PUBLISHER_ID) == (True, None)

        assert [r.path for r in network.requests_log] == [ACCOUNT_PATH]

    @parameterized.expand(
        [
            ("unauthenticated", 401, UNAUTHENTICATED_BODY, "reconnect the Google account"),
            ("permission_denied", 403, PERMISSION_DENIED_BODY, "cannot read this AdMob account"),
            ("not_found", 404, NOT_FOUND_BODY, "cannot read this AdMob account"),
        ]
    )
    def test_errors_map_to_actionable_messages(self, _name: str, status: int, body: Any, fragment: str) -> None:
        with scripted_network(always(ScriptedResponse(status=status, json=body))):
            ok, message = validate_credentials("access-token", PUBLISHER_ID)

        assert ok is False
        assert message is not None and fragment in message

    @parameterized.expand(
        [
            ("bad_format", "03/01/2026", "Invalid start date"),
            ("too_early", "2005-12-31", "on or after 2006-01-01"),
            ("future", "2026-04-01", "can't be in the future"),
        ]
    )
    def test_bad_start_date_is_rejected_before_any_request(self, _name: str, start_date: str, fragment: str) -> None:
        with scripted_network([]) as network:
            ok, message = validate_credentials("access-token", PUBLISHER_ID, start_date=start_date)

        assert ok is False
        assert message is not None and fragment in message
        assert network.requests_log == []
