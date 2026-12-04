import datetime
from typing import Any

import pytest
from unittest.mock import MagicMock

from products.warehouse_sources.sources.coinmarketcap._config import CoinMarketCapSourceConfig
from products.warehouse_sources.sources.coinmarketcap.coinmarketcap import (
    CoinMarketCapPaginator,
    CoinMarketCapResumeConfig,
    _history_start,
    _last_published_snapshot_date,
    _rows_from,
    _snapshot_start_date,
    validate_credentials,
)
from products.warehouse_sources.sources.coinmarketcap.settings import (
    CATEGORY_PAGE_SIZE,
    CMC_AI_BATCH_SIZE,
    CMC_AI_PAGE_SIZE,
    FEAR_AND_GREED_PAGE_SIZE,
    HISTORICAL_BACKFILL_DAYS,
    HISTORICAL_BATCH_SIZE,
    HISTORICAL_COIN_LIMIT,
    HISTORICAL_EXCHANGE_LIMIT,
    MARKET_PAIRS_PER_COIN_LIMIT,
    PAGE_SIZE,
)
from products.warehouse_sources.sources.coinmarketcap.source import CoinMarketCapSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


class TestCoinMarketCapPaginator:
    def test_get_resume_state_none_on_terminal_page(self) -> None:
        paginator = CoinMarketCapPaginator()
        paginator.update_state(MagicMock(), [])
        assert paginator.get_resume_state() is None


def _driver() -> SourceDriver:
    return SourceDriver(CoinMarketCapSource(), CoinMarketCapSourceConfig(api_key="test-key"))


def _response(body: dict[str, Any], status_code: int = 200) -> ScriptedResponse:
    return ScriptedResponse(status=status_code, json=body)


class TestCoinMarketCapSourceResumeBehavior:
    @staticmethod
    def _page_body(items: list[dict[str, Any]]) -> dict[str, Any]:
        return {"data": items, "status": {"error_code": 0, "error_message": None}}

    @pytest.mark.parametrize(
        ("endpoint", "list_key", "page_size"),
        [
            ("cryptocurrency_map", None, PAGE_SIZE),
            ("listings_latest", None, PAGE_SIZE),
            ("fiat_map", None, PAGE_SIZE),
            ("liquidations_by_cryptocurrency_latest", "cryptocurrencies", PAGE_SIZE),
            ("liquidations_by_exchange_latest", "exchanges", PAGE_SIZE),
            # A 5000-row `limit` here would be rejected, and a 250-row page would read as the last one.
            ("cmc_ai_latest", "insights", CMC_AI_PAGE_SIZE),
            # The history rejects any `limit` above 500.
            ("fear_and_greed_historical", None, FEAR_AND_GREED_PAGE_SIZE),
        ],
    )
    def test_fresh_run_saves_start_after_each_non_terminal_page(
        self, endpoint: str, list_key: str | None, page_size: int
    ) -> None:
        def body(items: list[dict[str, Any]]) -> dict[str, Any]:
            if list_key is None:
                return self._page_body(items)
            return {"data": {list_key: items, "total_size": page_size + 1, "has_more": False}}

        full_page = [{"id": i} for i in range(page_size)]
        result = _driver().run(endpoint, [_response(body(full_page)), _response(body([{"id": "x"}]))])

        # First request starts at 1; the second carries the advanced start.
        assert result.params("start") == ["1", str(1 + page_size)]
        assert result.params("limit") == [str(page_size), str(page_size)]
        assert result.saved_states == [CoinMarketCapResumeConfig(start=1 + page_size)]
        assert len(result.rows) == page_size + 1
        assert result.raised is None

    def test_resume_seeds_paginator_with_saved_start(self) -> None:
        result = _driver().run(
            "cryptocurrency_map",
            [_response(self._page_body([{"id": "resumed"}]))],
            resume_state=CoinMarketCapResumeConfig(start=1 + PAGE_SIZE),
        )

        assert result.params("start") == [str(1 + PAGE_SIZE)]
        assert result.rows == [{"id": "resumed"}]
        assert result.raised is None

    def test_does_not_load_state_when_cannot_resume(self) -> None:
        result = _driver().run("cryptocurrency_map", [_response(self._page_body([{"id": "a"}]))])

        assert result.params("start") == ["1"]
        assert result.raised is None


class TestValidateCredentials:
    @pytest.mark.parametrize(
        ("status_code", "expected_valid"),
        [
            (429, False),
        ],
    )
    def test_status_code_mapping(self, status_code: int, expected_valid: bool) -> None:
        with scripted_network(always(ScriptedResponse(status=status_code))) as network:
            valid, error = validate_credentials("test-key")
        assert valid is expected_valid
        if expected_valid:
            assert error is None
        else:
            assert error is not None
        assert network.requests_log[0].path == "/v1/key/info"
        assert network.requests_log[0].headers["x-cmc_pro_api_key"] == "test-key"


class TestRowsFrom:
    def test_object_map_flattens_symbol_keyed_lists(self) -> None:
        # Requesting by symbol wraps each value in a list, because a symbol isn't unique.
        rows = _rows_from("object_map", {"BTC": [{"id": 1}, {"id": 2}]})
        assert [row["id"] for row in rows] == [1, 2]

    def test_per_coin_quotes_stamps_coin_identity_on_each_quote(self) -> None:
        rows = _rows_from(
            "per_coin_quotes",
            {
                "1": {
                    "id": 1,
                    "name": "Bitcoin",
                    "symbol": "BTC",
                    "quotes": [
                        {"timestamp": "2026-01-01T00:00:00.000Z", "quote": {"USD": {"price": 1.0}}},
                        {"timestamp": "2026-01-02T00:00:00.000Z", "quote": {"USD": {"price": 2.0}}},
                    ],
                }
            },
        )

        assert len(rows) == 2
        assert all(row["id"] == 1 and row["symbol"] == "BTC" for row in rows)
        assert [row["timestamp"] for row in rows] == ["2026-01-01T00:00:00.000Z", "2026-01-02T00:00:00.000Z"]
        # The nested array must not survive onto the row, or every row carries the whole series.
        assert all("quotes" not in row for row in rows)

    def test_per_coin_quotes_handles_a_single_object_payload(self) -> None:
        # OHLCV historical returns the coin object directly when only one id is requested.
        rows = _rows_from(
            "per_coin_quotes",
            {"id": 1, "symbol": "BTC", "quotes": [{"time_open": "2026-01-01T00:00:00.000Z"}]},
        )
        assert rows == [{"id": 1, "symbol": "BTC", "time_open": "2026-01-01T00:00:00.000Z"}]

    def test_quote_list_reads_the_nested_series(self) -> None:
        rows = _rows_from("quote_list", {"quotes": [{"timestamp": "2026-01-01T00:00:00.000Z", "btc_dominance": 50.0}]})
        assert rows == [{"timestamp": "2026-01-01T00:00:00.000Z", "btc_dominance": 50.0}]

    def test_per_coin_insights_stamps_coin_identity_on_each_insight(self) -> None:
        rows = _rows_from(
            "per_coin_insights",
            {
                "coins": [
                    {
                        "crypto_id": 1,
                        "symbol": "BTC",
                        "insights": [
                            {"type": "fixed_question", "answer_id": "a1", "question_key": "overview"},
                            {"type": "top_news", "answer_id": "a2", "question_key": None},
                        ],
                    },
                    # Covered but nothing generated yet: the coin contributes no rows.
                    {"crypto_id": 1027, "symbol": "ETH", "insights": []},
                ],
                "total_size": 2,
                "has_more": False,
            },
        )

        assert [(row["crypto_id"], row["answer_id"]) for row in rows] == [(1, "a1"), (1, "a2")]
        assert all(row["symbol"] == "BTC" and "insights" not in row for row in rows)

    @pytest.mark.parametrize("data", [None, {}, {"quotes": None}])
    def test_quote_list_tolerates_an_empty_body(self, data: Any) -> None:
        assert _rows_from("quote_list", data) == []


class TestHistoryStart:
    def test_passes_a_string_watermark_through(self) -> None:
        assert _history_start("2026-01-01T00:00:00.000Z") == "2026-01-01T00:00:00.000Z"


class TestGetBatchRows:
    def test_global_metrics_makes_one_unbatched_request(self) -> None:
        result = _driver().run(
            "global_metrics_quotes_historical",
            [_response({"data": {"quotes": [{"timestamp": "2026-01-01T00:00:00.000Z"}]}})],
        )

        assert result.rows == [{"timestamp": "2026-01-01T00:00:00.000Z"}]
        assert result.paths == ["/v1/global-metrics/quotes/historical"]
        assert result.requests[0].param("id") is None
        assert result.requests[0].param("interval") == "daily"
        # No coin batches to resume through, so nothing should be checkpointed.
        assert result.saved_states == []
        assert result.raised is None

    def test_incremental_sends_the_watermark(self) -> None:
        watermark = datetime.datetime(2026, 3, 1, tzinfo=datetime.UTC)
        result = _driver().run(
            "global_metrics_quotes_historical",
            [_response({"data": {"quotes": []}})],
            incremental_field="timestamp",
            db_incremental_field_last_value=watermark,
        )
        assert result.requests[0].param("time_start") == watermark.isoformat()
        assert result.raised is None

    def test_info_walks_every_map_page(self) -> None:
        # The first page is full but carries one unusable row. The walk has to count the raw page,
        # or a single bad row ends it early and the table syncs an incomplete coin set.
        first_page = [{"id": i} for i in range(1, PAGE_SIZE)]
        first_page.append({"no_id": True})
        result = _driver().run(
            "cryptocurrency_info",
            [
                _response({"data": first_page}),
                _response({"data": [{"id": PAGE_SIZE + 1}]}),
                *[_response({"data": {}}) for _ in range(21)],
            ],
        )

        map_calls = [request for request in result.requests if request.path == "/v1/cryptocurrency/map"]
        assert [request.param("start") for request in map_calls] == ["1", str(1 + PAGE_SIZE)]
        assert result.raised is None

    def test_resume_holds_its_place_when_a_coin_leaves_the_universe(self) -> None:
        # Id 5 is gone since the attempt that checkpointed. A position-based cursor would slide the
        # whole tail forward by one and skip a coin that was never yielded.
        remaining = [coin_id for coin_id in range(1, HISTORICAL_BATCH_SIZE + 2) if coin_id != 5]
        result = _driver().run(
            "quotes_historical",
            [
                _response({"data": [{"id": coin_id} for coin_id in remaining]}),
                _response({"data": {}}),
            ],
            resume_state=CoinMarketCapResumeConfig(last_coin_id=HISTORICAL_BATCH_SIZE),
        )

        batch_calls = [request for request in result.requests if request.path == "/v3/cryptocurrency/quotes/historical"]
        assert len(batch_calls) == 1
        assert batch_calls[0].param("id") == str(HISTORICAL_BATCH_SIZE + 1)
        assert result.raised is None

    def test_exchange_info_batches_every_id_in_the_exchange_map(self) -> None:
        result = _driver().run(
            "exchange_info",
            [
                _response({"data": [{"id": 16}, {"id": 24}]}),
                _response({"data": {"16": {"id": 16}, "24": {"id": 24}}}),
            ],
        )

        map_call, info_call = result.requests
        # The ids come from the exchange map, not the cryptocurrency map.
        assert map_call.path == "/v1/exchange/map"
        assert info_call.path == "/v1/exchange/info"
        assert info_call.param("id") == "16,24"
        assert [row["id"] for row in result.rows] == [16, 24]
        assert result.raised is None

    def test_exchange_history_ranks_the_exchange_universe_by_volume(self) -> None:
        listings = {"data": [{"id": exchange_id} for exchange_id in range(HISTORICAL_BATCH_SIZE + 1, 0, -1)]}
        result = _driver().run(
            "exchange_quotes_historical",
            [_response(listings), _response({"data": {}}), _response({"data": {}})],
        )

        universe_call, first_batch, _ = result.requests
        # `market_cap` is not in this endpoint's sort enum — exchanges rank by traded volume.
        assert universe_call.path == "/v1/exchange/listings/latest"
        assert universe_call.param("sort") == "volume_24h"
        assert universe_call.param("sort_dir") == "desc"
        assert universe_call.param("limit") == str(HISTORICAL_EXCHANGE_LIMIT)

        assert first_batch.path == "/v1/exchange/quotes/historical"
        assert first_batch.param("id") == ",".join(str(i) for i in range(1, HISTORICAL_BATCH_SIZE + 1))
        assert first_batch.param("time_start") == _history_start(None)
        assert result.raised is None

    def test_cmc_ai_coins_batches_the_coverage_map_by_crypto_id(self) -> None:
        coverage = [{"crypto_id": coin_id} for coin_id in range(CMC_AI_BATCH_SIZE + 1, 0, -1)]
        result = _driver().run(
            "cmc_ai_coins_latest",
            [
                _response({"data": {"coins": coverage, "total_size": len(coverage), "has_more": False}}),
                _response({"data": {"coins": [{"crypto_id": 1, "insights": [{"answer_id": "a1"}]}]}}),
                _response({"data": {"coins": []}}),
            ],
        )

        map_call, first_batch, second_batch = result.requests
        assert map_call.path == "/v5/cmc-ai/coins/map"
        assert map_call.param("limit") == str(CMC_AI_PAGE_SIZE)
        # The coin list goes in `crypto_id`, not `id`, in ascending order so resume holds.
        assert first_batch.path == "/v5/cmc-ai/coins/latest"
        assert first_batch.param("id") is None
        assert first_batch.param("crypto_id") == ",".join(str(i) for i in range(1, CMC_AI_BATCH_SIZE + 1))
        assert first_batch.param("limit") == str(CMC_AI_BATCH_SIZE)
        assert second_batch.param("crypto_id") == str(CMC_AI_BATCH_SIZE + 1)
        assert result.rows == [{"crypto_id": 1, "answer_id": "a1"}]
        assert result.saved_states[-1] == CoinMarketCapResumeConfig(last_coin_id=CMC_AI_BATCH_SIZE + 1)
        assert result.raised is None


class TestLastPublishedSnapshotDate:
    @pytest.mark.parametrize(
        ("hour", "expected_day"),
        [
            # A completed day's snapshot lands ~30 minutes after midnight UTC, so before 01:00
            # yesterday is not there yet and asking for it would fail the sync.
            (0, 8),
            (1, 9),
            (23, 9),
        ],
    )
    def test_waits_for_the_snapshot_to_publish(self, hour: int, expected_day: int) -> None:
        now = datetime.datetime(2026, 3, 10, hour, 15, tzinfo=datetime.UTC)
        assert _last_published_snapshot_date(now) == datetime.date(2026, 3, expected_day)


class TestSnapshotStartDate:
    @pytest.mark.parametrize(
        "watermark",
        [
            "2026-03-01",
            "2026-03-01T00:00:00.000Z",
            datetime.date(2026, 3, 1),
            datetime.datetime(2026, 3, 1, 18, 0, tzinfo=datetime.UTC),
        ],
    )
    def test_reads_the_day_out_of_every_watermark_shape(self, watermark: Any) -> None:
        assert _snapshot_start_date(watermark) == datetime.date(2026, 3, 1)

    def test_unparseable_watermark_falls_back_rather_than_raising(self) -> None:
        expected = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=HISTORICAL_BACKFILL_DAYS)).date()
        assert _snapshot_start_date("not-a-date") == expected


class TestGetSnapshotRows:
    def test_resume_picks_up_the_day_after_the_checkpoint(self) -> None:
        last_day = _last_published_snapshot_date(datetime.datetime.now(datetime.UTC))
        checkpoint = last_day - datetime.timedelta(days=1)
        watermark = checkpoint - datetime.timedelta(days=1)
        result = _driver().run(
            "listings_historical",
            [_response({"data": [{"id": 1}]})],
            resume_state=CoinMarketCapResumeConfig(last_snapshot_date=checkpoint.isoformat()),
            incremental_field="snapshot_date",
            db_incremental_field_last_value=watermark.isoformat(),
        )
        assert result.params("date") == [last_day.isoformat()]
        assert result.rows == [{"id": 1, "snapshot_date": last_day.isoformat()}]
        assert result.raised is None


class TestBatchEndpointErrors:
    def test_a_plan_refusal_matches_a_non_retryable_error(self) -> None:
        # CoinMarketCap answers 403 when the plan doesn't cover an endpoint. Retrying can never
        # satisfy that, so the raised message has to match one of the source's declared patterns.
        result = _driver().run(
            "ohlcv_historical",
            [
                _response({"data": [{"id": 1}]}),
                _response({"status": {"error_code": 1006}}, status_code=403),
            ],
        )

        assert isinstance(result.raised, Exception)
        assert any(key in str(result.raised) for key in CoinMarketCapSource().get_non_retryable_errors())


class TestFearAndGreedHistorical:
    @pytest.mark.parametrize(
        "timestamp",
        [
            # What the live API sends.
            "1767225600",
            # What the docs promise. Both must land on the same primary key.
            "2026-01-01T00:00:00.000Z",
        ],
    )
    def test_reads_the_timestamp_into_a_datetime(self, timestamp: str) -> None:
        result = _driver().run(
            "fear_and_greed_historical",
            [_response({"data": [{"timestamp": timestamp, "value": 10, "value_classification": "Extreme fear"}]})],
        )

        assert result.paths == ["/v3/fear-and-greed/historical"]
        assert [row["timestamp"] for row in result.rows] == [datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)]
        assert result.raised is None


class TestGetFanOutRows:
    @staticmethod
    def _pairs(parent: dict[str, Any], market_ids: range) -> dict[str, Any]:
        return {"data": {**parent, "market_pairs": [{"market_id": market_id} for market_id in market_ids]}}

    def test_exchange_pairs_page_each_exchange_and_stamp_its_identity(self) -> None:
        exchange = {"id": 270, "name": "Binance", "slug": "binance"}
        result = _driver().run(
            "exchange_market_pairs_latest",
            [
                _response({"data": [{"id": 270}, {"id": 16}]}),
                _response(self._pairs({"id": 16, "name": "Poloniex", "slug": "poloniex"}, range(1, 3))),
                _response(self._pairs(exchange, range(PAGE_SIZE))),
                _response(self._pairs(exchange, range(PAGE_SIZE, PAGE_SIZE + 1))),
            ],
        )

        universe_call, *pair_calls = result.requests
        assert universe_call.path == "/v1/exchange/listings/latest"
        assert universe_call.param("limit") == str(HISTORICAL_EXCHANGE_LIMIT)
        assert [(call.param("id"), call.param("start")) for call in pair_calls] == [
            ("16", "1"),
            ("270", "1"),
            ("270", str(1 + PAGE_SIZE)),
        ]
        assert result.rows[0] == {
            "market_id": 1,
            "exchange_id": 16,
            "exchange_name": "Poloniex",
            "exchange_slug": "poloniex",
        }
        assert len(result.rows) == 2 + PAGE_SIZE + 1
        assert result.saved_states == [
            CoinMarketCapResumeConfig(last_parent_id="16"),
            CoinMarketCapResumeConfig(last_parent_id="16", parent_id="270", start=1 + PAGE_SIZE),
            CoinMarketCapResumeConfig(last_parent_id="270"),
        ]
        assert result.raised is None

    def test_resume_skips_done_parents_and_continues_the_open_one(self) -> None:
        exchange = {"id": 270, "name": "Binance", "slug": "binance"}
        result = _driver().run(
            "exchange_market_pairs_latest",
            [
                _response({"data": [{"id": 16}, {"id": 270}, {"id": 311}]}),
                _response(self._pairs(exchange, range(1))),
                _response(self._pairs({"id": 311}, range(0))),
            ],
            resume_state=CoinMarketCapResumeConfig(last_parent_id="16", parent_id="270", start=1 + PAGE_SIZE),
        )

        pair_calls = result.requests[1:]
        assert [(call.param("id"), call.param("start")) for call in pair_calls] == [
            ("270", str(1 + PAGE_SIZE)),
            ("311", "1"),
        ]
        assert result.raised is None

    def test_coin_pairs_read_one_page_per_coin(self) -> None:
        # Market pairs bill per pair returned, so a full page must not lead to a second one.
        bitcoin = {"id": 1, "name": "Bitcoin", "symbol": "BTC"}
        result = _driver().run(
            "cryptocurrency_market_pairs_latest",
            [
                _response({"data": [{"id": 1}]}),
                _response(self._pairs(bitcoin, range(MARKET_PAIRS_PER_COIN_LIMIT))),
            ],
        )

        universe_call, pair_call = result.requests
        assert universe_call.path == "/v1/cryptocurrency/listings/latest"
        assert universe_call.param("limit") == str(HISTORICAL_COIN_LIMIT)
        assert pair_call.path == "/v2/cryptocurrency/market-pairs/latest"
        assert pair_call.param("limit") == str(MARKET_PAIRS_PER_COIN_LIMIT)
        assert len(result.rows) == MARKET_PAIRS_PER_COIN_LIMIT
        assert result.rows[0] == {"market_id": 0, "crypto_id": 1, "crypto_name": "Bitcoin", "crypto_symbol": "BTC"}
        assert result.raised is None

    def test_category_coins_walk_every_category_by_its_string_id(self) -> None:
        result = _driver().run(
            "category_coins",
            [
                _response({"data": [{"id": "6051a82566fc1b42617d6dc6"}, {"id": "605e2ce9d41eae1066535f7c"}]}),
                _response({"data": {"id": "6051a82566fc1b42617d6dc6", "name": "Memes", "coins": []}}),
                _response(
                    {
                        "data": {
                            "id": "605e2ce9d41eae1066535f7c",
                            "name": "a16z Portfolio",
                            "market_cap": 1.0,
                            "coins": [{"id": 1, "name": "Bitcoin"}],
                        }
                    }
                ),
            ],
        )

        categories_call, *coin_calls = result.requests
        assert categories_call.path == "/v1/cryptocurrency/categories"
        # This endpoint rejects a `limit` above 1000.
        assert [call.param("limit") for call in coin_calls] == [str(CATEGORY_PAGE_SIZE)] * 2
        # The category's own `id`, `name` and statistics must not overwrite the coin's columns.
        assert result.rows == [
            {"id": 1, "name": "Bitcoin", "category_id": "605e2ce9d41eae1066535f7c", "category_name": "a16z Portfolio"}
        ]
        assert result.raised is None
