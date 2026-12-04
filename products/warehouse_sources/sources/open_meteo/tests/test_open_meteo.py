import json
from datetime import UTC, date, datetime
from typing import Any

import pytest
import time_machine
from unittest import mock

import requests

from products.warehouse_sources.sources.open_meteo._config import OpenMeteoSourceConfig
from products.warehouse_sources.sources.open_meteo.open_meteo import (
    ARCHIVE_WINDOW_DAYS,
    MAX_LABEL_LENGTH,
    MAX_LOCATIONS,
    Location,
    OpenMeteoResumeConfig,
    _fetch,
    _redact_apikey,
    build_params,
    normalize_rows,
    parse_locations,
    parse_start_date,
    resolve_archive_range,
    validate_credentials,
)
from products.warehouse_sources.sources.open_meteo.settings import OPEN_METEO_ENDPOINTS
from products.warehouse_sources.sources.open_meteo.source import OpenMeteoSource
from products.warehouse_sources.sources.sdk import RESTClientRetryableError
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

LONDON = Location(51.5074, -0.1278, "London")


def _response(status: int = 200, body: dict[str, Any] | None = None) -> mock.MagicMock:
    response = mock.MagicMock()
    response.status_code = status
    response.ok = 200 <= status < 300
    response.reason = "Bad Request" if status == 400 else "Unauthorized" if status == 401 else "OK"
    response.json.return_value = body if body is not None else {}
    response.text = json.dumps(body or {})
    response.raise_for_status.side_effect = (
        None
        if response.ok
        else requests.HTTPError(
            f"{status} Server Error for url: https://api.open-meteo.com/v1/forecast?apikey=secret",
            response=requests.Response(),
        )
    )
    return response


def _hourly_body(times: list[str], **series: list[Any]) -> dict[str, Any]:
    return {
        "latitude": 51.5,
        "longitude": -0.125,
        "elevation": 23.0,
        "timezone": "GMT",
        "utc_offset_seconds": 0,
        "hourly": {"time": times, **series},
    }


def _fake_session(responses: list[mock.MagicMock]) -> mock.MagicMock:
    session = mock.MagicMock()
    session.get.side_effect = responses
    return session


class TestParseLocations:
    @pytest.mark.parametrize(
        "raw,message",
        [
            (None, "At least one location"),
            ("", "At least one location"),
            ("   \n  ", "At least one location"),
            ("51.5", "must be in the form"),
            ("abc,def", "non-numeric"),
            ("91,0", "out of range"),
            ("0,181", "out of range"),
            # Two identical coordinates would share a `location_id` and merge into a single row.
            ("51.5,-0.12,London\n51.5,-0.12,Londres", "repeats a location"),
        ],
    )
    def test_invalid_raises(self, raw: str | None, message: str) -> None:
        with pytest.raises(ValueError, match=message):
            parse_locations(raw)

    def test_rejects_more_than_max_locations(self) -> None:
        raw = "\n".join(f"{index}.5,0" for index in range(MAX_LOCATIONS + 1))
        with pytest.raises(ValueError, match="Too many locations"):
            parse_locations(raw)

    def test_rejects_an_oversized_label(self) -> None:
        # The label is copied onto every row of every batch, so an unbounded one is amplified by the
        # batch's row count and can exhaust the worker.
        with pytest.raises(ValueError, match="label of"):
            parse_locations(f"51.5,-0.12,{'x' * (MAX_LABEL_LENGTH + 1)}")


class TestParseStartDate:
    @pytest.mark.parametrize("raw", ["01/01/2024", "2024-13-01", "yesterday"])
    def test_invalid_raises(self, raw: str) -> None:
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            parse_start_date(raw)


class TestRequestBuilding:
    def test_params_carry_the_endpoint_block_and_variables(self) -> None:
        endpoint = OPEN_METEO_ENDPOINTS["weather_archive_daily"]
        params = build_params(endpoint, LONDON, None, start=date(2026, 1, 1), end=date(2026, 1, 31))

        assert params["latitude"] == LONDON.latitude
        assert params["longitude"] == LONDON.longitude
        assert params["daily"] == ",".join(endpoint.variables)
        assert "hourly" not in params
        assert params["timezone"] == "GMT"
        assert params["start_date"] == "2026-01-01"
        assert params["end_date"] == "2026-01-31"
        assert "apikey" not in params

    def test_rolling_params_have_no_date_window_and_carry_the_key(self) -> None:
        params = build_params(OPEN_METEO_ENDPOINTS["air_quality_hourly"], LONDON, "secret")

        assert "start_date" not in params
        assert "end_date" not in params
        assert params["past_days"] == 7
        assert params["forecast_days"] == 5
        assert params["apikey"] == "secret"

    def test_redacts_the_api_key(self) -> None:
        assert _redact_apikey("...?latitude=1&apikey=secret&hourly=x") == "...?latitude=1&apikey=REDACTED&hourly=x"


class TestNormalizeRows:
    def test_current_block_yields_a_single_flat_row(self) -> None:
        payload = {
            "latitude": 51.5,
            "longitude": -0.125,
            "current": {"time": "2026-01-01T00:15", "interval": 900, "temperature_2m": 4.2},
        }

        rows = normalize_rows(OPEN_METEO_ENDPOINTS["weather_current"], payload, LONDON)

        assert len(rows) == 1
        assert rows[0]["temperature_2m"] == 4.2
        assert rows[0]["interval"] == 900
        assert rows[0]["time_utc"] == datetime(2026, 1, 1, 0, 15, tzinfo=UTC)

    @pytest.mark.parametrize("payload", [{}, {"hourly": None}, {"hourly": {"time": None}}])
    def test_missing_block_yields_no_rows(self, payload: dict[str, Any]) -> None:
        assert normalize_rows(OPEN_METEO_ENDPOINTS["weather_archive_hourly"], payload, LONDON) == []

    @pytest.mark.parametrize("payload", [{}, {"current": None}, {"current": {"temperature_2m": 4.2}}])
    def test_current_block_without_a_timestamp_yields_no_rows(self, payload: dict[str, Any]) -> None:
        # `time_utc` is the partition key, so a row without one is unusable. Dropping it matches the
        # hourly/daily path rather than raising a `KeyError` out of the middle of a sync.
        assert normalize_rows(OPEN_METEO_ENDPOINTS["weather_current"], payload, LONDON) == []


class TestFetch:
    def test_maps_401_to_the_permanent_api_key_error(self) -> None:
        session = _fake_session([_response(401, {"error": True, "reason": "Invalid API key"})])

        with pytest.raises(requests.HTTPError, match="Open-Meteo rejected the API key"):
            _fetch(session, "https://customer-api.open-meteo.com/v1/forecast")

    @pytest.mark.parametrize("status", [400, 404])
    def test_maps_other_4xx_to_the_permanent_request_error_with_the_reason(self, status: int) -> None:
        session = _fake_session(
            [_response(status, {"error": True, "reason": "Latitude must be in range of -90 to 90"})]
        )

        with pytest.raises(requests.HTTPError, match="Latitude must be in range"):
            _fetch(session, "https://archive-api.open-meteo.com/v1/archive")

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_transient_statuses_are_not_reported_as_permanent_rejections(self, status: int) -> None:
        # The tracked session's adapter already retried these; surfacing them under the
        # `get_non_retryable_errors` wording would permanently disable the source instead.
        session = _fake_session([_response(status, {})])

        with pytest.raises(requests.HTTPError) as excinfo:
            _fetch(session, "https://api.open-meteo.com/v1/forecast")

        assert "Open-Meteo rejected" not in str(excinfo.value)
        assert "apikey=REDACTED" in str(excinfo.value)

    def test_falls_back_to_the_http_reason_when_the_error_body_is_not_json(self) -> None:
        response = _response(400, {})
        response.json.side_effect = ValueError("no json here")
        session = _fake_session([response])

        with pytest.raises(requests.HTTPError, match="Bad Request"):
            _fetch(session, "https://archive-api.open-meteo.com/v1/archive")

    @pytest.mark.parametrize(
        "error",
        [
            requests.ConnectionError(
                "HTTPSConnectionPool(host='customer-api.open-meteo.com', port=443): Max retries exceeded "
                "with url: /v1/forecast?latitude=51.5&apikey=super-secret&hourly=temperature_2m"
            ),
            requests.Timeout("Read timed out for url: /v1/forecast?apikey=super-secret"),
            requests.exceptions.RetryError("too many retries: /v1/archive?apikey=super-secret&start_date=2024-01-01"),
        ],
    )
    def test_transport_errors_never_carry_the_api_key(self, error: Exception) -> None:
        # These propagate out of the sync into `ExternalDataJob.latest_error` and the logs, so the
        # commercial key must not survive in the message. The exception type is kept intact so
        # callers classify the failure exactly as they did before.
        session = mock.MagicMock()
        session.get.side_effect = error

        with pytest.raises(requests.RequestException) as excinfo:
            _fetch(session, "https://customer-api.open-meteo.com/v1/forecast?apikey=super-secret")

        assert isinstance(excinfo.value, type(error))
        assert "super-secret" not in str(excinfo.value)
        assert "apikey=REDACTED" in str(excinfo.value)
        # The original, unredacted exception must not ride along as the chained cause either.
        assert excinfo.value.__cause__ is None
        assert excinfo.value.__context__ is None or excinfo.value.__suppress_context__

    def test_a_subclass_that_cannot_be_rebuilt_still_has_the_key_stripped(self) -> None:
        # Some `RequestException` subclasses take a stricter signature than a single message
        # (`JSONDecodeError`, for one). Losing the exact class is acceptable; leaking the key is not.
        class StrictError(requests.RequestException):
            def __init__(self, message: str, code: int) -> None:
                super().__init__(message)
                self.code = code

        session = mock.MagicMock()
        session.get.side_effect = StrictError("failed for url: /v1/forecast?apikey=super-secret", 7)

        with pytest.raises(requests.RequestException) as excinfo:
            _fetch(session, "https://customer-api.open-meteo.com/v1/forecast?apikey=super-secret")

        assert "super-secret" not in str(excinfo.value)
        assert "apikey=REDACTED" in str(excinfo.value)

    def test_a_non_json_success_body_is_retryable(self) -> None:
        # A 2xx that will not decode is a truncated transfer or an edge error page, so it must stay
        # retryable and stop short of surfacing as a bare `JSONDecodeError` out of the activity.
        response = _response(200)
        response.url = "https://customer-api.open-meteo.com/v1/archive?latitude=51.5&apikey=super-secret"
        response.json.side_effect = requests.exceptions.JSONDecodeError("Expecting value", "<html>Gateway</html>", 0)
        session = _fake_session([response])

        with pytest.raises(RESTClientRetryableError) as excinfo:
            _fetch(session, "https://archive-api.open-meteo.com/v1/archive?apikey=super-secret")

        assert "super-secret" not in str(excinfo.value)
        assert "latitude" not in str(excinfo.value)


class TestResolveArchiveRange:
    TODAY = date(2026, 6, 1)

    @pytest.mark.parametrize(
        "watermark",
        [datetime(2026, 5, 20, 6, 0, tzinfo=UTC), date(2026, 5, 20), "2026-05-20T06:00"],
    )
    def test_watermark_wins_over_the_configured_start(self, watermark: Any) -> None:
        start, end = resolve_archive_range(date(2020, 1, 1), watermark, self.TODAY)

        assert start == date(2026, 5, 20)
        assert end == self.TODAY

    @pytest.mark.parametrize(
        "configured_start,watermark,expected_start",
        [
            (date(2010, 1, 1), None, date(2016, 1, 1)),
            (None, datetime(2015, 12, 30, tzinfo=UTC), date(2016, 1, 1)),
            (date(2020, 1, 1), None, date(2020, 1, 1)),
            (date(2010, 1, 1), datetime(2026, 5, 20, tzinfo=UTC), date(2026, 5, 20)),
        ],
    )
    def test_start_never_goes_below_the_endpoint_floor(
        self, configured_start: date | None, watermark: Any, expected_start: date
    ) -> None:
        start, _ = resolve_archive_range(configured_start, watermark, self.TODAY, min_start=date(2016, 1, 1))

        assert start == expected_start


class TestArchiveWindowing:
    @time_machine.travel("2026-03-01", tick=False)
    def test_windows_are_contiguous_and_never_overlap(self) -> None:
        result = SourceDriver(
            OpenMeteoSource(),
            OpenMeteoSourceConfig(locations="51.5074,-0.1278,London\n40.7128,-74.006", start_date="2026-01-01"),
        ).run(
            "weather_archive_hourly",
            [ScriptedResponse(json=_hourly_body(["2026-01-01T00:00"], temperature_2m=[1.0])) for _ in range(4)],
        )

        assert result.raised is None
        boundaries = [
            (date.fromisoformat(request.param("start_date") or ""), date.fromisoformat(request.param("end_date") or ""))
            for request in result.requests
        ]
        assert len(boundaries) == 4
        first, second = boundaries[0], boundaries[2]
        assert (first[1] - first[0]).days == ARCHIVE_WINDOW_DAYS - 1
        assert (second[0] - first[1]).days == 1
        assert result.saved_states == [
            OpenMeteoResumeConfig(next_start_date="2026-02-01"),
            OpenMeteoResumeConfig(next_start_date="2026-03-02"),
        ]
        assert result.final_state is None

    @time_machine.travel("2026-03-01", tick=False)
    def test_resumes_from_the_saved_window(self) -> None:
        result = SourceDriver(
            OpenMeteoSource(),
            OpenMeteoSourceConfig(locations="51.5074,-0.1278,London\n40.7128,-74.006", start_date="2026-01-01"),
        ).run(
            "weather_archive_hourly",
            [ScriptedResponse(json=_hourly_body(["2026-02-01T00:00"], temperature_2m=[1.0])) for _ in range(2)],
            resume_state=OpenMeteoResumeConfig(next_start_date="2026-02-01"),
        )

        assert result.raised is None
        assert result.params("start_date") == ["2026-02-01", "2026-02-01"]

    @time_machine.travel("2026-03-01", tick=False)
    def test_makes_no_requests_when_the_watermark_is_already_current(self) -> None:
        result = SourceDriver(OpenMeteoSource(), OpenMeteoSourceConfig(locations="51.5074,-0.1278,London")).run(
            "weather_archive_hourly",
            [],
            incremental_field="time_utc",
            db_incremental_field_last_value=datetime(2026, 3, 5, tzinfo=UTC),
        )

        assert result.raised is None
        assert result.items == []
        assert result.requests == []


class TestRollingEndpoints:
    def test_one_request_and_batch_per_location_with_no_date_window(self) -> None:
        result = SourceDriver(
            OpenMeteoSource(), OpenMeteoSourceConfig(locations="51.5074,-0.1278,London\n40.7128,-74.006")
        ).run(
            "weather_forecast_hourly",
            [ScriptedResponse(json=_hourly_body(["2026-01-01T00:00"], temperature_2m=[1.0])) for _ in range(2)],
        )

        assert result.raised is None
        assert len(result.items) == 2
        assert len(result.requests) == 2
        assert result.params("start_date") == [None, None]
        assert result.saved_states == [OpenMeteoResumeConfig(location_index=1), OpenMeteoResumeConfig(location_index=2)]
        assert result.final_state is None


class TestForecastArchivesAndRollingProducts:
    # Each product lives on its own host, so a request sent to the wrong one gets a 404 that
    # disables the schema. The forecast archives also answer a start date before 2016 with a 400.
    @time_machine.travel("2016-01-20", tick=False)
    @pytest.mark.parametrize(
        "endpoint,api_key,origin,path,start_date",
        [
            (
                "historical_forecast_hourly",
                None,
                "https://historical-forecast-api.open-meteo.com",
                "/v1/forecast",
                "2016-01-01",
            ),
            (
                "historical_forecast_hourly",
                "secret",
                "https://customer-historical-forecast-api.open-meteo.com",
                "/v1/forecast",
                "2016-01-01",
            ),
            ("previous_runs_hourly", None, "https://previous-runs-api.open-meteo.com", "/v1/forecast", "2016-01-01"),
            ("ensemble_hourly", None, "https://ensemble-api.open-meteo.com", "/v1/ensemble", None),
            ("ensemble_hourly", "secret", "https://customer-ensemble-api.open-meteo.com", "/v1/ensemble", None),
            ("marine_hourly", None, "https://marine-api.open-meteo.com", "/v1/marine", None),
        ],
    )
    def test_requests_go_to_the_product_host_within_its_date_range(
        self, endpoint: str, api_key: str | None, origin: str, path: str, start_date: str | None
    ) -> None:
        result = SourceDriver(
            OpenMeteoSource(),
            OpenMeteoSourceConfig(locations="51.5074,-0.1278,London", start_date="2010-01-01", api_key=api_key),
        ).run(endpoint, [ScriptedResponse(json=_hourly_body(["2016-01-01T00:00"], temperature_2m=[1.0]))])

        assert result.raised is None
        assert [(request.origin, request.path) for request in result.requests] == [(origin, path)]
        assert result.params("start_date") == [start_date]


class TestOpenMeteoSourceResponse:
    def test_bad_locations_fail_before_any_request_is_made(self) -> None:
        result = SourceDriver(OpenMeteoSource(), OpenMeteoSourceConfig(locations="91,0")).run("weather_current", [])

        assert isinstance(result.raised, ValueError)
        assert "out of range" in str(result.raised)
        assert result.requests == []


class TestValidateCredentials:
    @pytest.mark.parametrize(
        "locations,start_date,message",
        [
            ("", None, "At least one location"),
            ("91,0", None, "out of range"),
            ("51.5,-0.12", "01/01/2024", "YYYY-MM-DD"),
        ],
    )
    def test_rejects_bad_config_without_calling_the_api(
        self, locations: str, start_date: str | None, message: str
    ) -> None:
        with scripted_network([]) as network:
            ok, error = validate_credentials(locations, None, start_date)

        assert ok is False
        assert error is not None and message in error
        assert network.requests_log == []
        assert network.session_options == []

    @pytest.mark.parametrize(
        "status,body,expected_ok,expected_message",
        [
            (200, {}, True, None),
            (401, {"reason": "Invalid API key"}, False, "rejected the API key"),
            (400, {"reason": "Latitude must be in range of -90 to 90"}, False, "Latitude must be in range"),
            (500, {}, False, "status 500"),
        ],
    )
    def test_maps_status_codes(
        self, status: int, body: dict[str, Any], expected_ok: bool, expected_message: str | None
    ) -> None:
        with scripted_network(always(ScriptedResponse(status=status, json=body))) as network:
            ok, error = validate_credentials("51.5,-0.12", None, None)

        assert network.requests_log[0].path == "/v1/forecast"
        assert ok is expected_ok
        if expected_message is None:
            assert error is None
        else:
            assert error is not None and expected_message in error

    def test_non_json_error_body_still_reports_the_status(self) -> None:
        with scripted_network(always(ScriptedResponse(status=500, body=b"not json"))):
            ok, error = validate_credentials("51.5,-0.12", None, None)

        assert ok is False
        assert error == "Open-Meteo returned status 500"

    def test_unreachable_api_is_reported_as_a_retryable_message(self) -> None:
        with scripted_network(always(ConnectionError("boom"))):
            ok, error = validate_credentials("51.5,-0.12", None, None)

        assert ok is False
        assert error == "Could not reach the Open-Meteo API. Please try again."
