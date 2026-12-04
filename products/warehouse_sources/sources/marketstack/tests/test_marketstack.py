from datetime import datetime
from typing import Any

import pytest

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.marketstack._config import MarketstackSourceConfig
from products.warehouse_sources.sources.marketstack.marketstack import (
    MARKETSTACK_API_VERSION_V1,
    MARKETSTACK_API_VERSION_V2,
    MarketstackResumeConfig,
    _format_date,
    marketstack_base_url,
    validate_credentials,
)
from products.warehouse_sources.sources.marketstack.source import MarketstackSource
from products.warehouse_sources.sources.sdk import RESTClientRetryableError
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


def _driver(
    symbols: str | None = "AAPL",
    access_key: str = "supersecret",
    cik_codes: str | None = None,
    commodity_names: str | None = None,
) -> SourceDriver:
    return SourceDriver(
        MarketstackSource(),
        MarketstackSourceConfig(
            access_key=access_key, symbols=symbols, cik_codes=cik_codes, commodity_names=commodity_names
        ),
    )


def _page(data: list[dict[str, Any]] | None, *, total: int | None = None, drop_data: bool = False) -> ScriptedResponse:
    body: dict[str, Any] = {"pagination": {"limit": 1000, "offset": 0, "count": len(data or []), "total": total}}
    if not drop_data:
        body["data"] = data or []
    return ScriptedResponse(json=body)


def _error_body(code: str) -> ScriptedResponse:
    # Marketstack signals API-level errors with an HTTP 200 body envelope.
    return ScriptedResponse(json={"error": {"code": code, "message": "boom"}})


class TestFormatDate:
    @parameterized.expand(
        [
            ("datetime", datetime(2021, 4, 9, 12, 30), "2021-04-09"),
            ("iso_string", "2021-04-09T00:00:00+0000", "2021-04-09"),
            ("date_string", "2020-08-31", "2020-08-31"),
        ]
    )
    def test_formats_to_yyyy_mm_dd(self, _name: str, value: Any, expected: str) -> None:
        assert _format_date(value) == expected


class TestPagination:
    def test_paginates_until_total_reached(self) -> None:
        page1 = [{"symbol": "AAPL", "date": f"d{i}"} for i in range(1000)]
        page2 = [{"symbol": "AAPL", "date": f"d{i}"} for i in range(1000, 2000)]

        result = _driver().run("eod", [_page(page1, total=2000), _page(page2, total=2000)])

        assert result.raised is None
        assert result.rows == page1 + page2
        assert result.params("offset") == ["0", "1000"]
        assert result.params("limit") == ["1000", "1000"]
        assert len(result.requests) == 2

    def test_resumes_from_the_saved_offset(self) -> None:
        rows = [{"symbol": "AAPL", "date": "d2000"}]

        result = _driver().run("eod", [_page(rows, total=2001)], resume_state=MarketstackResumeConfig(next_offset=2000))

        assert result.raised is None
        assert result.rows == rows
        assert result.params("offset") == ["2000"]

    def test_missing_data_key_raises_loudly(self) -> None:
        result = _driver(symbols=None).run("currencies", [_page(None, drop_data=True)])

        # A 200 body without "data" (an unrecognized error envelope or changed shape) fails loud
        # rather than silently syncing 0 rows.
        assert isinstance(result.raised, ValueError)
        assert "matched nothing" in str(result.raised)


class TestRequiresSymbols:
    @parameterized.expand(
        [
            ("eod", "[missing_symbols]"),
            ("intraday", "[missing_symbols]"),
            ("splits", "[missing_symbols]"),
            ("dividends", "[missing_symbols]"),
            ("tickerinfo", "[missing_symbols]"),
            ("companyratings", "[missing_symbols]"),
            ("submissions", "[missing_cik_codes]"),
            ("commodities", "[missing_commodity_names]"),
            ("commoditieshistory", "[missing_commodity_names]"),
        ]
    )
    def test_endpoints_require_their_lookup_values(self, endpoint: str, expected_code: str) -> None:
        # Selecting a table with nothing to look up is a permanent misconfiguration.
        result = _driver(symbols=None).run(endpoint, [])
        assert isinstance(result.raised, ValueError)
        assert expected_code in str(result.raised)
        assert result.requests == []

    def test_blank_symbols_treated_as_missing(self) -> None:
        result = _driver(symbols="   ").run("eod", [])
        assert isinstance(result.raised, ValueError)
        assert "[missing_symbols]" in str(result.raised)
        assert result.requests == []


class TestBodyErrorEnvelope:
    def test_permanent_body_code_raises_and_hides_secret(self) -> None:
        result = _driver().run("eod", [_error_body("invalid_access_key")])

        assert isinstance(result.raised, ValueError)
        # The stable [code] token is what get_non_retryable_errors matches on.
        assert "[invalid_access_key]" in str(result.raised)
        # The access_key secret value must never leak into the user-visible error.
        assert "supersecret" not in str(result.raised)
        # Permanent: raised on the first response, never retried.
        assert len(result.requests) == 1

    @parameterized.expand([("rate_limit_reached",), ("too_many_requests",)])
    def test_rate_limit_body_code_is_retryable(self, code: str) -> None:
        result = _driver().run("eod", always(_error_body(code)))

        assert isinstance(result.raised, RESTClientRetryableError)
        # Retried up to the client's default attempt cap, then re-raised.
        assert len(result.requests) == 5


class TestHttpErrors:
    @parameterized.expand([("unauthorized", 401, "401"), ("forbidden", 403, "403")])
    def test_hard_auth_status_raises_without_leaking_secret(self, _name: str, status: int, expected: str) -> None:
        result = _driver().run("eod", [ScriptedResponse(status=status, json={"data": [], "pagination": {}})])

        assert isinstance(result.raised, ValueError)
        assert expected in str(result.raised)
        assert "supersecret" not in str(result.raised)
        assert "access_key" not in str(result.raised)
        # Permanent credential/plan problem — not retried.
        assert len(result.requests) == 1

    @parameterized.expand([("rate_limited", 429), ("server_error", 503)])
    def test_retryable_status_retries_then_raises(self, _name: str, status: int) -> None:
        result = _driver().run("eod", always(ScriptedResponse(status=status, json={})))

        assert isinstance(result.raised, RESTClientRetryableError)
        assert len(result.requests) == 5


class TestSourceResponse:
    @parameterized.expand(
        [
            ("eod", ["symbol", "exchange", "date"], "date"),
            ("intraday", ["symbol", "exchange", "date"], "date"),
            ("splits", ["symbol", "date"], "date"),
            ("dividends", ["symbol", "date"], "date"),
            ("tickers", ["symbol"], None),
            ("exchanges", ["mic"], None),
            ("currencies", ["code"], None),
            ("timezones", ["timezone"], None),
        ]
    )
    def test_source_response_keys_and_partitioning(
        self, endpoint: str, expected_keys: list[str], expected_partition: str | None
    ) -> None:
        result = _driver().run(endpoint, [_page([])])

        assert result.raised is None
        assert result.response is not None
        assert result.response.name == endpoint
        assert result.response.primary_keys == expected_keys
        assert result.response.sort_mode == "asc"
        if expected_partition is None:
            assert result.response.partition_keys is None
        else:
            assert result.response.partition_keys == [expected_partition]
            assert result.response.partition_mode == "datetime"


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("ok", 200, {"data": []}, True),
            ("unauthorized", 401, {"error": {"code": "invalid_access_key"}}, False),
            ("ok_status_but_error_body", 200, {"error": {"code": "usage_limit_reached"}}, False),
        ]
    )
    def test_status_and_body_mapping(self, _name: str, status: int, body: dict, expected: bool) -> None:
        with scripted_network([ScriptedResponse(status=status, json=body)]) as network:
            assert validate_credentials("k", MARKETSTACK_API_VERSION_V2) is expected

        assert network.requests_log[0].param("access_key") == "k"
        assert network.requests_log[0].param("limit") == "1"

    def test_handles_network_error(self) -> None:
        with scripted_network(always(requests.ConnectionError("boom"))) as network:
            assert validate_credentials("k", MARKETSTACK_API_VERSION_V2) is False

        assert {request.path for request in network.requests_log} == {"/v2/exchanges"}

    @parameterized.expand(
        [
            (MARKETSTACK_API_VERSION_V1, "https://api.marketstack.com/v1/exchanges"),
            (MARKETSTACK_API_VERSION_V2, "https://api.marketstack.com/v2/exchanges"),
        ]
    )
    def test_probe_url_matches_pinned_version(self, version: str, expected_url: str) -> None:
        with scripted_network([ScriptedResponse(json={"data": []})]) as network:
            assert validate_credentials("k", version) is True

        assert network.requests_log[0].url.split("?", 1)[0] == expected_url


class TestBaseUrl:
    @parameterized.expand(
        [
            (MARKETSTACK_API_VERSION_V1, "https://api.marketstack.com/v1"),
            (MARKETSTACK_API_VERSION_V2, "https://api.marketstack.com/v2"),
        ]
    )
    def test_base_url_per_supported_version(self, version: str, expected: str) -> None:
        assert marketstack_base_url(version) == expected

    def test_unknown_version_raises(self) -> None:
        # A pin with no mapped base URL must fail loud rather than silently drop the version segment.
        with pytest.raises(ValueError, match="Unsupported Marketstack API version"):
            marketstack_base_url("v3")

    @parameterized.expand([(MARKETSTACK_API_VERSION_V1,), (MARKETSTACK_API_VERSION_V2,)])
    def test_request_hits_pinned_version_host(self, version: str) -> None:
        result = _driver(symbols=None).run("currencies", [_page([{"code": "USD"}])], api_version=version)

        assert result.raised is None
        assert result.rows == [{"code": "USD"}]
        assert result.requests[0].path.startswith(f"/{version}/")


class TestFanOutEndpoints:
    @parameterized.expand(
        [
            (
                "tickerinfo_one_row_per_symbol",
                "tickerinfo",
                {"data": {"name": "Apple Inc", "sector": "Technology", "key_executives": [{"name": "A"}]}},
                [{"ticker": "AAPL", "name": "Apple Inc", "sector": "Technology", "key_executives": [{"name": "A"}]}],
            ),
            (
                "companyratings_flattens_rating",
                "companyratings",
                {
                    "status": {"code": 200, "message": "ok"},
                    "result": {
                        "basics": {"company_name": "Apple Inc", "ticker": "AAPL"},
                        "output": {
                            "analyst_consensus": {"consensus_conclusion": "Buy"},
                            "analysts": [
                                {
                                    "analyst_name": "Jane Doe",
                                    "analyst_firm": "Example Securities",
                                    "analyst_role": "Analyst",
                                    "rating": {"date_rating": "2026-09-01", "price_target": "250", "rated": "buy"},
                                },
                                {"analyst_name": "John Roe", "analyst_firm": "Sample Capital", "rating": None},
                            ],
                        },
                    },
                },
                [
                    {
                        "ticker": "AAPL",
                        "company_name": "Apple Inc",
                        "analyst_name": "Jane Doe",
                        "analyst_firm": "Example Securities",
                        "analyst_role": "Analyst",
                        "date_rating": "2026-09-01",
                        "price_target": "250",
                        "rated": "buy",
                    },
                    {
                        "ticker": "AAPL",
                        "company_name": "Apple Inc",
                        "analyst_name": "John Roe",
                        "analyst_firm": "Sample Capital",
                    },
                ],
            ),
            (
                "companyratings_without_analysts_yields_nothing",
                "companyratings",
                {"result": {"basics": {"ticker": "AAPL"}, "output": {"analysts": None}}},
                [],
            ),
            (
                "submissions_transposes_filing_arrays",
                "submissions",
                {
                    "data": {
                        "cik_code": "0000000001",
                        "company_name": "Example Corp",
                        "tickers": ["EXMP"],
                        "filings": {
                            "recent": {
                                "accession_number": ["0000000001-26-000002", "0000000001-26-000001"],
                                "filing_date": ["2026-08-01", "2026-05-01"],
                                "form": ["10-Q"],
                            },
                            "files": [],
                        },
                    }
                },
                [
                    {
                        "cik_code": "0000000001",
                        "company_name": "Example Corp",
                        "accession_number": "0000000001-26-000002",
                        "filing_date": "2026-08-01",
                        "form": "10-Q",
                    },
                    {
                        "cik_code": "0000000001",
                        "company_name": "Example Corp",
                        "accession_number": "0000000001-26-000001",
                        "filing_date": "2026-05-01",
                        "form": None,
                    },
                ],
            ),
            (
                "commodities_keeps_snapshot_row",
                "commodities",
                {"data": [{"commodity_name": "gold", "commodity_price": "100.5", "percentage_day": "0.4%"}]},
                [{"commodity_name": "gold", "commodity_price": "100.5", "percentage_day": "0.4%"}],
            ),
            (
                "commoditieshistory_one_row_per_price",
                "commoditieshistory",
                {
                    "result": {
                        "basics": {"frequency": "1day"},
                        "data": [
                            {
                                "commodity_unit": "USD/t.oz",
                                "commodity_prices": [
                                    {"date": "2026-09-01", "commodity_price": "100.5"},
                                    {"date": "2026-09-02", "commodity_price": "101.25"},
                                ],
                            },
                            {"commodity_name": "gold", "commodity_prices": None},
                        ],
                    }
                },
                [
                    {
                        "commodity_name": "gold",
                        "commodity_unit": "USD/t.oz",
                        "frequency": "1day",
                        "date": "2026-09-01",
                        "commodity_price": "100.5",
                    },
                    {
                        "commodity_name": "gold",
                        "commodity_unit": "USD/t.oz",
                        "frequency": "1day",
                        "date": "2026-09-02",
                        "commodity_price": "101.25",
                    },
                ],
            ),
        ]
    )
    def test_row_shaping(self, _name: str, endpoint: str, body: dict[str, Any], expected: list[dict]) -> None:
        result = _driver(cik_codes="0000000001", commodity_names="gold").run(endpoint, [ScriptedResponse(json=body)])

        assert result.raised is None
        assert result.rows == expected
        assert result.paths == [f"/v2/{endpoint}"]

    def test_walks_each_distinct_value_and_saves_state_before_yielding(self) -> None:
        def ratings(ticker: str) -> ScriptedResponse:
            return ScriptedResponse(
                json={
                    "result": {
                        "basics": {"ticker": ticker},
                        "output": {"analysts": [{"analyst_name": "Jane Doe", "rating": {"date_rating": "2026-09-01"}}]},
                    }
                }
            )

        result = _driver(symbols=" AAPL, MSFT,AAPL,").run("companyratings", [ratings("AAPL"), ratings("MSFT")])

        assert result.raised is None
        assert result.params("ticker") == ["AAPL", "MSFT"]
        assert [row["ticker"] for row in result.rows] == ["AAPL", "MSFT"]
        assert result.committed_states == [MarketstackResumeConfig(next_offset=1)]

    def test_resumes_from_the_next_value(self) -> None:
        result = _driver(symbols="AAPL,MSFT").run(
            "tickerinfo",
            [ScriptedResponse(json={"data": {"ticker": "MSFT"}})],
            resume_state=MarketstackResumeConfig(next_offset=1),
        )

        assert result.raised is None
        assert result.params("ticker") == ["MSFT"]

    def test_error_envelope_fails_loud(self) -> None:
        result = _driver().run(
            "tickerinfo",
            [ScriptedResponse(json={"error": {"code": "function_access_restricted", "message": "Upgrade your plan."}})],
        )

        assert isinstance(result.raised, ValueError)
        assert "[function_access_restricted]" in str(result.raised)
        assert "supersecret" not in str(result.raised)

    @parameterized.expand(
        [
            ("full_refresh", None, None),
            ("incremental", "2026-09-02", "2026-09-02"),
        ]
    )
    def test_commodity_history_windows_on_the_cursor(
        self, _name: str, last_value: str | None, expected_date_from: str | None
    ) -> None:
        empty = ScriptedResponse(json={"result": {"basics": {}, "data": []}})

        result = _driver(commodity_names="gold").run(
            "commoditieshistory",
            [empty],
            db_incremental_field_last_value=last_value,
            should_use_incremental_field=last_value is not None,
        )

        assert result.raised is None
        assert result.params("commodity_name") == ["gold"]
        assert result.params("date_from") == ([expected_date_from] if expected_date_from else [None])
        assert result.response is not None
        # One series per commodity, so the rows are not one ascending series.
        assert result.response.sort_mode is None
        assert result.response.partition_keys == ["date"]


class TestBondFanOut:
    def test_requests_each_listed_country(self) -> None:
        countries = _page([{"country": "germany"}, {"country": "japan"}, {"country": "germany"}, {}], total=4)
        bond = ScriptedResponse(json={"data": [{"type": "10Y", "yield": "2.5"}]})

        result = _driver(symbols=None).run("bond", [countries, bond, bond])

        assert result.raised is None
        assert result.paths == ["/v2/bondlist", "/v2/bond", "/v2/bond"]
        assert result.params("country") == [None, "germany", "japan"]
        assert [(row["country"], row["type"]) for row in result.rows] == [("germany", "10Y"), ("japan", "10Y")]

    def test_resumes_from_the_next_country(self) -> None:
        countries = _page([{"country": "germany"}, {"country": "japan"}], total=2)
        bond = ScriptedResponse(json={"data": [{"country": "japan", "type": "10Y"}]})

        result = _driver(symbols=None).run(
            "bond", [countries, bond], resume_state=MarketstackResumeConfig(next_offset=1)
        )

        assert result.raised is None
        assert result.params("country") == [None, "japan"]
        assert result.rows == [{"country": "japan", "type": "10Y"}]
