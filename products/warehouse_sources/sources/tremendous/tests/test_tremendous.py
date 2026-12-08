from datetime import UTC, date, datetime
from typing import Any

from parameterized import parameterized

from products.warehouse_sources.sources.sdk import RESTClientRetryableError
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    RecordedRequest,
    Script,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
)
from products.warehouse_sources.sources.tremendous._config import TremendousSourceConfig
from products.warehouse_sources.sources.tremendous.settings import ENDPOINTS, TREMENDOUS_ENDPOINTS
from products.warehouse_sources.sources.tremendous.source import TremendousSource
from products.warehouse_sources.sources.tremendous.tremendous import (
    TremendousResumeConfig,
    _balance_transaction_row_id,
    _fraud_review_reward_id,
    _to_iso_datetime,
    base_url_for_environment,
    validate_credentials,
)


def _response(items: list[dict[str, Any]], *, data_key: str = "orders") -> ScriptedResponse:
    return ScriptedResponse(json={data_key: items, "total_count": len(items)})


def _run(
    endpoint: str,
    script: Script,
    resume_state: TremendousResumeConfig | None = None,
    **kwargs: Any,
) -> DriveResult:
    driver = SourceDriver(TremendousSource(), TremendousSourceConfig(api_key="tremendous-key"))
    return driver.run(endpoint, script, resume_state=resume_state, **kwargs)


class TestPagination:
    @parameterized.expand([("orders",), ("topups",)])
    def test_resumes_from_saved_offset(self, endpoint: str) -> None:
        data_key = TREMENDOUS_ENDPOINTS[endpoint].data_key
        result = _run(
            endpoint, [_response([{"id": "X"}], data_key=data_key)], resume_state=TremendousResumeConfig(offset=1000)
        )

        # The initial (offset=0) page must never be re-fetched on resume.
        assert result.params("offset") == ["1000"]

    @parameterized.expand(
        [
            # The server picks the page size, so a page shorter than any limit must not end the walk.
            ("stops_at_total_count", [3, 2], 5, ["0", "3"]),
            ("total_count_missing_stops_on_empty_page", [3, 2, 0], None, ["0", "3", "5"]),
            ("empty_first_page", [0], 0, ["0"]),
        ]
    )
    def test_topups_advance_offset_by_rows_received(
        self, _name: str, page_sizes: list[int], total_count: int | None, expected_offsets: list[str]
    ) -> None:
        pages: list[ScriptedResponse] = []
        next_id = 0
        for size in page_sizes:
            rows = [{"id": f"TOPUP{next_id + i}", "created_at": "2026-01-02T03:04:05Z"} for i in range(size)]
            next_id += size
            body: dict[str, Any] = {"topups": rows}
            if total_count is not None:
                body["total_count"] = total_count
            pages.append(ScriptedResponse(json=body))

        result = _run("topups", pages)

        assert result.raised is None
        assert result.params("offset") == expected_offsets
        assert result.params("limit") == [None] * len(expected_offsets)
        assert [row["id"] for row in result.rows] == [f"TOPUP{i}" for i in range(sum(page_sizes))]

    @parameterized.expand([("orders",), ("balance_transactions",)])
    def test_incremental_watermark_sent_as_created_at_gte_on_every_page(self, endpoint: str) -> None:
        config = TREMENDOUS_ENDPOINTS[endpoint]
        full_page = [{"created_at": f"2026-01-03T00:00:{i:02d}Z"} for i in range(config.page_size)]

        result = _run(
            endpoint,
            [_response(full_page, data_key=config.data_key), _response([], data_key=config.data_key)],
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        )

        assert len(result.requests) == 2
        assert result.params("created_at[gte]") == ["2026-01-02T03:04:05+00:00"] * 2

    def test_pins_redirects_off(self) -> None:
        # Redirect-following would replay the Bearer key to whatever host Tremendous redirects to.
        result = _run(
            "orders",
            always(ScriptedResponse(status=302, headers={"Location": "https://attacker.example/steal"})),
        )

        assert result.raised is not None
        assert {request.origin for request in result.requests} == {"https://www.tremendous.com"}

    def test_unexpected_payload_is_retryable(self) -> None:
        # A 200 whose body isn't the expected {data_key: [...]} shape is retried, then re-raised.
        result = _run("orders", always(ScriptedResponse(json={"total_count": 0})))

        assert isinstance(result.raised, RESTClientRetryableError)

    @parameterized.expand(
        [
            ("non_dict_body", [{"id": "A"}]),
            ("missing_data_key", {"total_count": 0}),
            ("data_key_not_a_list", {"orders": {"id": "A"}}),
        ]
    )
    def test_unexpected_payload_shapes_are_retryable(self, _name: str, body: Any) -> None:
        result = _run("orders", always(ScriptedResponse(json=body)))

        assert isinstance(result.raised, RESTClientRetryableError)


class TestConnectedOrganizationMembersFanOut:
    def test_walks_every_page_of_every_parent(self) -> None:
        page_size = TREMENDOUS_ENDPOINTS["connected_organization_members"].page_size
        members = {
            "ORG_A": [{"id": f"MEMBER_A{i}", "connected_organization_id": "ORG_A"} for i in range(page_size + 1)],
            "ORG_B": [],
        }

        def answer(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/connected_organizations"):
                # One id-less parent must be skipped, not bound as an empty filter.
                parents: list[dict[str, Any]] = [{"id": "ORG_A"}, {"id": None}, {"id": "ORG_B"}]
                return _response(parents, data_key="connected_organizations")
            offset = int(request.param("offset") or 0)
            rows = members[request.param("connected_organization_id") or ""][offset : offset + page_size]
            return _response(rows, data_key="connected_organization_members")

        result = _run("connected_organization_members", answer)

        assert result.raised is None
        assert [
            (r.path.rsplit("/", 1)[-1], r.param("connected_organization_id"), r.param("offset"))
            for r in result.requests
        ] == [
            ("connected_organizations", None, "0"),
            ("connected_organization_members", "ORG_A", "0"),
            ("connected_organization_members", "ORG_A", str(page_size)),
            ("connected_organization_members", "ORG_B", "0"),
        ]
        assert [row["id"] for row in result.rows] == [f"MEMBER_A{i}" for i in range(page_size + 1)]
        assert result.response is not None
        # Rows arrive parent by parent, so they are not one ordered series.
        assert result.response.sort_mode is None


class TestHelpers:
    @parameterized.expand(
        [
            ("aware_datetime", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), "2026-01-02T03:04:05+00:00"),
            ("naive_datetime", datetime(2026, 1, 2, 3, 4, 5), "2026-01-02T03:04:05+00:00"),
            ("date", date(2026, 1, 2), "2026-01-02T00:00:00+00:00"),
            ("string_passthrough", "2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z"),
            ("none", None, None),
            ("empty_string", "", None),
        ]
    )
    def test_to_iso_datetime(self, _name: str, value: Any, expected: str | None) -> None:
        assert _to_iso_datetime(value) == expected

    @parameterized.expand(
        [
            ("production", "https://www.tremendous.com/api/v2"),
            ("sandbox", "https://testflight.tremendous.com/api/v2"),
            # Unknown values fall back to production rather than building a bad URL.
            ("bogus", "https://www.tremendous.com/api/v2"),
        ]
    )
    def test_base_url_for_environment(self, environment: str, expected: str) -> None:
        assert base_url_for_environment(environment) == expected


def _bt_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "created_at": "2026-01-02T03:04:05Z",
        "amount": 25.0,
        "currency_code": "USD",
        "action": "Order",
        "description": "Order payment",
        "balance": 975.0,
        "order": {"id": "ORDER123", "external_id": None, "payment": {"subtotal": 25.0, "total": 25.0, "fees": 0.0}},
    }
    row.update(overrides)
    return row


class TestBalanceTransactionRowId:
    @parameterized.expand(
        [
            # `balance` may be backfilled late (null -> value); re-keying on it would duplicate
            # every backfilled row on the next incremental fetch.
            ("balance_backfilled", {"balance": None}, {"balance": 975.0}, True),
            # The embedded order payment grows a refund block once an order is canceled.
            (
                "order_refund_added",
                {},
                {
                    "order": {
                        "id": "ORDER123",
                        "payment": {"total": 25.0, "refund": {"total": 25.0, "currency_code": "USD"}},
                    }
                },
                True,
            ),
            # int/float representation drift must not re-key existing rows.
            ("amount_int_vs_float", {"amount": 25}, {"amount": 25.0}, True),
            # Dropping any discriminator from the hash would collapse distinct ledger rows.
            ("different_created_at", {}, {"created_at": "2026-01-02T03:04:06Z"}, False),
            ("different_amount", {}, {"amount": 26.0}, False),
            ("different_currency", {}, {"currency_code": "EUR"}, False),
            ("different_action", {}, {"action": "Refund"}, False),
            ("different_description", {}, {"description": "Something else"}, False),
            ("different_order_id", {}, {"order": {"id": "ORDER999"}}, False),
            ("order_absent", {}, {"order": None}, False),
        ]
    )
    def test_id_tracks_stable_fields_only(
        self, _name: str, left: dict[str, Any], right: dict[str, Any], same: bool
    ) -> None:
        left_id = _balance_transaction_row_id(_bt_row(**left))["id"]
        right_id = _balance_transaction_row_id(_bt_row(**right))["id"]
        assert (left_id == right_id) is same


class TestFraudReviewRewardId:
    @parameterized.expand(
        [
            ("reward_present", {"reward": {"id": "REWARD1", "order_id": "ORDER1"}}, "REWARD1"),
            ("reward_null", {"reward": None}, None),
            ("reward_missing", {}, None),
            ("reward_not_an_object", {"reward": "REWARD1"}, None),
        ]
    )
    def test_lifts_reward_id(self, _name: str, row: dict[str, Any], expected: str | None) -> None:
        assert _fraud_review_reward_id({"status": "flagged", **row})["reward_id"] == expected

    def test_sync_lifts_reward_id_onto_rows(self) -> None:
        result = _run(
            "fraud_reviews",
            [_response([{"status": "blocked", "reward": {"id": "REWARD1"}}], data_key="fraud_reviews")],
        )

        assert [row["reward_id"] for row in result.rows] == ["REWARD1"]
        assert result.params("limit") == ["100"]


class TestValidateCredentials:
    def test_pins_redirects_off(self) -> None:
        with scripted_network([ScriptedResponse(json={})]) as network:
            validate_credentials("tremendous-key", "production")
        assert network.session_options
        assert all(options["allow_redirects"] is False for options in network.session_options)


class TestTremendousSourceResponse:
    @parameterized.expand([(e,) for e in ENDPOINTS])
    def test_source_response_shape(self, endpoint: str) -> None:
        config = TREMENDOUS_ENDPOINTS[endpoint]
        response = _run(endpoint, []).response
        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == config.primary_keys
        if config.fanout_parent is None:
            # Tremendous lists are creation-date DESC; declaring asc would corrupt the incremental watermark.
            assert response.sort_mode == "desc"
        if config.partition_key:
            assert response.partition_mode == "datetime"
            assert response.partition_keys == ["created_at"]
        else:
            assert response.partition_mode is None

    def test_partition_keys_are_stable_creation_timestamps(self) -> None:
        # Partition keys must never be updated_at-style fields, which rewrite partitions every sync.
        assert {c.partition_key for c in TREMENDOUS_ENDPOINTS.values()} == {"created_at", None}
