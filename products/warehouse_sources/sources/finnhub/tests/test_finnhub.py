from datetime import UTC, date, datetime
from typing import Any

import pytest
import time_machine
from unittest.mock import MagicMock

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.finnhub import finnhub
from products.warehouse_sources.sources.finnhub._config import FinnhubSourceConfig
from products.warehouse_sources.sources.finnhub.finnhub import (
    FinnhubRowCapExceededError,
    _expand_columnar,
    _extract_rows,
    _fetch,
    _parse_symbols,
    _request_params,
    _to_date,
    finnhub_source,
    validate_credentials,
)
from products.warehouse_sources.sources.finnhub.settings import FINNHUB_ENDPOINTS
from products.warehouse_sources.sources.finnhub.source import FinnhubSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network


def _driver(**overrides: Any) -> SourceDriver:
    config: dict[str, Any] = {"api_key": "k", "symbols": "AAPL", "indices": "^GSPC", "exchange": "US"}
    config.update(overrides)
    return SourceDriver(FinnhubSource(), FinnhubSourceConfig.from_dict(config))


class TestParseSymbols:
    @parameterized.expand(
        [
            ("comma", "AAPL,MSFT", ["AAPL", "MSFT"]),
            ("comma_space", "AAPL, MSFT, GOOGL", ["AAPL", "MSFT", "GOOGL"]),
            ("lowercase_uppercased", "aapl,msft", ["AAPL", "MSFT"]),
            ("whitespace_separated", "AAPL MSFT", ["AAPL", "MSFT"]),
            ("newline_separated", "AAPL\nMSFT", ["AAPL", "MSFT"]),
            ("dedupes_preserving_order", "AAPL,MSFT,AAPL", ["AAPL", "MSFT"]),
            ("strips_blanks", "AAPL,,  ,MSFT", ["AAPL", "MSFT"]),
            ("empty_string", "", []),
            ("none", None, []),
        ]
    )
    def test_parse_symbols(self, _name: str, raw: str | None, expected: list[str]) -> None:
        assert _parse_symbols(raw) == expected

    def test_caps_fan_out_and_warns(self) -> None:
        raw = ",".join(f"SYM{i}" for i in range(finnhub.MAX_SYMBOLS + 50))
        logger = MagicMock()
        parsed = _parse_symbols(raw, logger)
        assert len(parsed) == finnhub.MAX_SYMBOLS
        logger.warning.assert_called_once()


class TestToDate:
    @parameterized.expand(
        [
            ("epoch_seconds", 1577836800, date(2020, 1, 1)),
            ("epoch_float", 1577836800.0, date(2020, 1, 1)),
            ("aware_datetime", datetime(2021, 6, 15, 23, 0, tzinfo=UTC), date(2021, 6, 15)),
            ("naive_datetime", datetime(2021, 6, 15, 12, 0), date(2021, 6, 15)),
            ("date_passthrough", date(2022, 3, 4), date(2022, 3, 4)),
            ("iso_string", "2022-03-04T10:11:12Z", date(2022, 3, 4)),
            ("date_string", "2022-03-04", date(2022, 3, 4)),
        ]
    )
    def test_to_date(self, _name: str, value: Any, expected: date) -> None:
        assert _to_date(value) == expected


class TestExtractRows:
    def test_single_object_empty_returns_nothing(self) -> None:
        # Finnhub returns an empty object for an unknown symbol — that must not become a row.
        assert _extract_rows({}, FINNHUB_ENDPOINTS["quote"]) == []

    @parameterized.expand(
        [
            ("no_data_status", {"s": "no_data", "t": [], "c": []}),
            ("missing_status", {"t": [100], "c": [1.0]}),
            ("no_arrays", {"s": "ok"}),
            ("not_a_dict", []),
        ]
    )
    def test_columnar_non_ok_returns_empty(self, _name: str, payload: Any) -> None:
        assert _expand_columnar(payload) == []

    @parameterized.expand(
        [
            ("non_string_entries", ["AAPL", 7, None], [{"peer": "AAPL"}]),
            ("blank_entries", ["AAPL", ""], [{"peer": "AAPL"}]),
            ("not_a_list", {"error": "boom"}, []),
        ]
    )
    def test_string_array_skips_unusable_entries(self, _name: str, payload: Any, expected: Any) -> None:
        assert _extract_rows(payload, FINNHUB_ENDPOINTS["peers"]) == expected

    @parameterized.expand(
        [
            ("breakdown_absent", {"constituents": ["SAN.MC", "IBE.MC"]}),
            ("breakdown_empty", {"constituents": ["SAN.MC", "IBE.MC"], "constituentsBreakdown": []}),
        ]
    )
    def test_index_constituents_fall_back_to_the_plain_symbol_list(self, _name: str, payload: Any) -> None:
        # Plans without the breakdown still return the symbol array; it lands in the same column.
        assert _extract_rows(payload, FINNHUB_ENDPOINTS["index_constituents"]) == [
            {"symbol": "SAN.MC"},
            {"symbol": "IBE.MC"},
        ]


class TestRequestParams:
    @time_machine.travel("2024-06-15", tick=False)
    def test_candles_window_starts_at_midnight_of_the_watermark_day(self) -> None:
        # The stored cursor is a candle timestamp mid-window; rounding down re-fetches that day.
        params = _request_params(FINNHUB_ENDPOINTS["stock_candles"], "AAPL", "US", True, 1717000000)
        assert params["from"] == 1716940800  # 2024-05-29T00:00:00Z
        assert params["to"] == 1718496000


class TestGetRows:
    def test_market_wide_endpoint_single_request(self) -> None:
        result = _driver(symbols=None).run(
            "stock_symbols", [ScriptedResponse(json=[{"symbol": "AAPL"}, {"symbol": "MSFT"}])]
        )
        assert result.raised is None
        assert result.items == [[{"symbol": "AAPL"}, {"symbol": "MSFT"}]]
        assert result.paths == ["/api/v1/stock/symbol"]

    def test_fan_out_one_request_per_symbol_injecting_symbol(self) -> None:
        result = _driver(symbols="AAPL, MSFT").run(
            "quote", [ScriptedResponse(json={"c": 1.0}), ScriptedResponse(json={"c": 2.0})]
        )
        # One batch per symbol, each carrying the injected ticker (quote omits it upstream).
        assert result.raised is None
        assert result.items == [[{"c": 1.0, "symbol": "AAPL"}], [{"c": 2.0, "symbol": "MSFT"}]]
        assert result.params("symbol") == ["AAPL", "MSFT"]

    def test_company_news_sorted_ascending_and_symbol_injected(self) -> None:
        result = _driver().run(
            "company_news", [ScriptedResponse(json=[{"id": 2, "datetime": 200}, {"id": 1, "datetime": 100}])]
        )
        assert result.raised is None
        assert result.items == [
            [
                {"id": 1, "datetime": 100, "symbol": "AAPL"},
                {"id": 2, "datetime": 200, "symbol": "AAPL"},
            ]
        ]

    def test_company_news_missing_datetime_raises(self) -> None:
        # `datetime` is the incremental watermark — a row missing it must fail loudly rather
        # than silently sorting to epoch 0 and corrupting the checkpoint.
        result = _driver().run("company_news", [ScriptedResponse(json=[{"id": 1, "datetime": 100}, {"id": 2}])])
        assert isinstance(result.raised, KeyError)

    def test_candles_emitted_as_rows_with_symbol(self) -> None:
        result = _driver().run("stock_candles", [ScriptedResponse(json={"s": "ok", "t": [200, 100], "c": [2.0, 1.0]})])
        # Sorted ascending on the declared `t` watermark, with the requested ticker injected.
        assert result.raised is None
        assert result.items == [[{"t": 100, "c": 1.0, "symbol": "AAPL"}, {"t": 200, "c": 2.0, "symbol": "AAPL"}]]

    def test_raises_when_a_response_hits_the_documented_cap(self) -> None:
        # Insider transactions cap at 100 rows per call with no pagination — a full page means
        # the API silently dropped the rest of the window. Emitting that subset would let the
        # cursor advance past the missing rows, so the sync must fail instead of checkpointing.
        rows = [{"symbol": "AAPL", "transactionDate": f"2024-01-{i % 28 + 1:02d}"} for i in range(100)]
        logger = MagicMock()
        result = _driver().run("insider_transactions", [ScriptedResponse(json={"data": rows})], logger=logger)
        assert isinstance(result.raised, FinnhubRowCapExceededError)
        logger.error.assert_called_once()

    def test_index_constituents_fan_out_over_indices_injecting_the_index(self) -> None:
        result = _driver(symbols="MSFT").run(
            "index_constituents",
            [ScriptedResponse(json={"constituentsBreakdown": [{"symbol": "AAPL", "weight": 7.0}]})],
        )
        # The fan-out reads Indices, not Symbols, and the constituent keeps its own `symbol`.
        assert result.raised is None
        assert result.params("symbol") == ["^GSPC"]
        assert result.items == [[{"symbol": "AAPL", "weight": 7.0, "index_symbol": "^GSPC"}]]

    def test_index_constituents_with_no_indices_yields_nothing_and_warns(self) -> None:
        # A configured Symbols list must not be mistaken for an index list.
        logger = MagicMock()
        result = _driver(indices=None).run("index_constituents", [], logger=logger)
        assert result.raised is None
        assert result.items == []
        assert result.requests == []
        assert "Indices" in logger.warning.call_args[0][0]

    @parameterized.expand(
        [
            ("eps_estimates", "/api/v1/stock/eps-estimate", "epsAvg"),
            ("revenue_estimates", "/api/v1/stock/revenue-estimate", "revenueAvg"),
            ("ebitda_estimates", "/api/v1/stock/ebitda-estimate", "ebitdaAvg"),
            ("ebit_estimates", "/api/v1/stock/ebit-estimate", "ebitAvg"),
        ]
    )
    def test_estimates_request_the_quarterly_series_and_unwrap_data(
        self, endpoint: str, path: str, metric: str
    ) -> None:
        result = _driver().run(
            endpoint,
            [
                ScriptedResponse(
                    json={
                        "symbol": "AAPL",
                        "freq": "quarterly",
                        "data": [{"period": "2025-03-31", metric: 1.5, "year": 2025, "quarter": 1}],
                    }
                )
            ],
        )
        assert result.raised is None
        assert result.paths == [path]
        assert result.params("freq") == ["quarterly"]
        assert result.items == [[{"period": "2025-03-31", metric: 1.5, "year": 2025, "quarter": 1, "symbol": "AAPL"}]]

    @parameterized.expand(
        [
            # Full refresh reaches back the configured five years.
            ("full_refresh", {}, "2019-06-17"),
            # Incremental starts on the day of the epoch-seconds watermark.
            (
                "incremental",
                {"incremental_field": "gradeTime", "db_incremental_field_last_value": 1717000000},
                "2024-05-29",
            ),
        ]
    )
    @time_machine.travel("2024-06-15", tick=False)
    def test_upgrade_downgrade_window_and_order(self, _name: str, inputs: dict[str, Any], expected_from: str) -> None:
        result = _driver().run(
            "upgrade_downgrade",
            [
                ScriptedResponse(
                    json=[
                        {"symbol": "AAPL", "company": "B", "gradeTime": 1718000000, "action": "up"},
                        {"symbol": "AAPL", "company": "A", "gradeTime": 1717500000, "action": "down"},
                    ]
                )
            ],
            **inputs,
        )
        assert result.raised is None
        assert result.params("from") == [expected_from]
        assert result.params("to") == ["2024-06-15"]
        assert [row["gradeTime"] for row in result.items[0]] == [1717500000, 1718000000]

    @time_machine.travel("2024-06-15", tick=False)
    def test_stock_splits_incremental_starts_at_the_saved_split_date(self) -> None:
        result = _driver().run(
            "stock_splits",
            [ScriptedResponse(json=[{"symbol": "AAPL", "date": "2024-06-10", "fromFactor": 1, "toFactor": 4}])],
            incremental_field="date",
            db_incremental_field_last_value=date(2020, 8, 31),
        )
        assert result.raised is None
        assert result.params("from") == ["2020-08-31"]
        assert result.items == [[{"symbol": "AAPL", "date": "2024-06-10", "fromFactor": 1, "toFactor": 4}]]

    def test_calendar_unwraps_data_key(self) -> None:
        result = _driver(symbols=None).run(
            "earnings_calendar",
            [ScriptedResponse(json={"earningsCalendar": [{"symbol": "AAPL", "date": "2024-01-01"}]})],
        )
        assert result.raised is None
        assert result.items == [[{"symbol": "AAPL", "date": "2024-01-01"}]]


class TestFinnhubSource:
    @parameterized.expand(
        [
            ("stock_symbols", ["symbol"], None, None),
            ("market_news", ["id"], None, None),
            ("ipo_calendar", ["symbol", "date"], "date", None),
            ("earnings_calendar", ["symbol", "date"], "date", None),
            ("country", ["code2"], None, None),
            ("company_profile", ["symbol"], None, None),
            ("quote", ["symbol"], None, None),
            ("company_news", ["id", "symbol"], None, None),
            ("recommendation_trends", ["symbol", "period"], "period", None),
            ("earnings_surprises", ["symbol", "period"], "period", None),
            ("financials_reported", ["symbol", "accessNumber"], "endDate", None),
            ("stock_candles", ["symbol", "t"], "t", None),
            ("sec_filings", ["symbol", "accessNumber"], "filedDate", None),
            (
                "insider_transactions",
                [
                    "symbol",
                    "name",
                    "transactionDate",
                    "filingDate",
                    "transactionCode",
                    "change",
                    "transactionPrice",
                ],
                "transactionDate",
                None,
            ),
            ("dividends", ["symbol", "date", "amount"], "date", None),
            ("peers", ["symbol", "peer"], None, None),
            ("index_constituents", ["index_symbol", "symbol"], None, None),
            ("economic_calendar", ["country", "event", "time"], "time", None),
        ]
    )
    def test_source_response_keys_and_partitioning(
        self, endpoint: str, expected_keys: list[str], partition_key: str | None, sort_mode: str | None
    ) -> None:
        response = finnhub_source(api_key="k", endpoint=endpoint, symbols="AAPL", exchange="US", logger=MagicMock())
        assert response.name == endpoint
        assert response.primary_keys == expected_keys
        assert response.sort_mode == sort_mode
        if partition_key:
            assert response.partition_mode == "datetime"
            assert response.partition_keys == [partition_key]
        else:
            assert response.partition_keys is None


class TestFetch:
    @staticmethod
    def _response(status_code: int, url: str, reason: str) -> MagicMock:
        response = MagicMock()
        response.status_code = status_code
        response.ok = status_code < 400
        response.reason = reason
        response.url = url
        response.text = "error body"
        return response

    def test_4xx_error_does_not_leak_api_key(self) -> None:
        # Even if the key ever lands in the request URL (redirect / future query-param auth),
        # the rebuilt HTTPError must contain only scheme/host/path — never the query string.
        session = MagicMock()
        session.get.return_value = self._response(
            401, "https://finnhub.io/api/v1/quote?token=SECRETKEY&symbol=AAPL", "Unauthorized"
        )
        with pytest.raises(requests.HTTPError) as exc:
            _fetch(session, "/quote", {"symbol": "AAPL"}, MagicMock())
        message = str(exc.value)
        assert "SECRETKEY" not in message
        assert message == "401 Client Error: Unauthorized for url: https://finnhub.io/api/v1/quote"

    def test_4xx_error_keeps_non_retryable_prefix(self) -> None:
        # get_non_retryable_errors() keys off this stable status/host prefix.
        session = MagicMock()
        session.get.return_value = self._response(403, "https://finnhub.io/api/v1/stock/metric", "Forbidden")
        with pytest.raises(requests.HTTPError) as exc:
            _fetch(session, "/stock/metric", {}, MagicMock())
        assert str(exc.value).startswith("403 Client Error: Forbidden for url: https://finnhub.io")


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("ok", 200, None, True),
            ("unauthorized", 401, None, False),
            ("forbidden_at_create_is_accepted", 403, None, True),
            ("forbidden_for_schema_is_rejected", 403, "quote", False),
            ("server_error", 500, None, False),
            ("bad_request", 400, None, False),
            ("connection_error", None, None, False),
        ]
    )
    def test_validate_credentials(
        self, _name: str, status_code: int | None, schema_name: str | None, expected_valid: bool
    ) -> None:
        answer = ConnectionError("connection refused") if status_code is None else ScriptedResponse(status=status_code)
        with scripted_network([answer]):
            valid, _msg = validate_credentials("key", schema_name)
        assert valid is expected_valid

    def test_validate_credentials_probes_quote(self) -> None:
        with scripted_network([ScriptedResponse(status=200)]) as network:
            validate_credentials("key")
        assert network.requests_log[0].path == "/api/v1/quote"
        assert network.requests_log[0].param("symbol") == "AAPL"
        assert network.requests_log[0].headers["x-finnhub-token"] == "key"


if __name__ == "__main__":
    pytest.main([__file__])
