from datetime import UTC, datetime
from typing import Any, Optional

import pytest

from products.warehouse_sources.sources.autumn._config import AutumnSourceConfig
from products.warehouse_sources.sources.autumn.autumn import (
    UNSUPPORTED_API_VERSION_PREFIX,
    AutumnResumeConfig,
    _build_request_body,
    validate_credentials,
)
from products.warehouse_sources.sources.autumn.settings import AUTUMN_ENDPOINTS
from products.warehouse_sources.sources.autumn.source import AutumnSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network

WATERMARK_MS = 1704067200000


class TestBuildRequestBody:
    @pytest.mark.parametrize(
        ("api_version", "endpoint", "should_use_incremental_field", "incremental_field", "last_value", "expected"),
        [
            ("2.3.0", "Customers", False, None, None, {"limit": 100}),
            ("2.3.0", "Events", False, None, None, {"limit": 1000}),
            ("2.3.0", "Invoices", False, None, None, {"limit": 500}),
            # First incremental sync has no watermark yet — no custom_range.
            ("2.3.0", "Events", True, "timestamp", None, {"limit": 1000}),
            (
                "2.3.0",
                "Events",
                True,
                "timestamp",
                WATERMARK_MS,
                {"limit": 1000, "custom_range": {"start": WATERMARK_MS}},
            ),
            # The user's chosen incremental field is honored — an unknown field is not
            # silently mapped onto the timestamp filter.
            ("2.3.0", "Events", True, "created_at", WATERMARK_MS, {"limit": 1000}),
            # Only events.list supports the server-side time filter.
            ("2.3.0", "Customers", True, "created_at", WATERMARK_MS, {"limit": 100}),
            ("2.3.0", "Coupons", False, None, None, {}),
            # The cross-customer lists default to live rows and cap pages at 200 on every version.
            ("2.3.0", "Balances", False, None, None, {"limit": 200, "statuses": ["active", "expired"]}),
            (
                "2.3.0",
                "Subscriptions",
                False,
                None,
                None,
                {"limit": 200, "statuses": ["active", "scheduled", "expired"]},
            ),
            # 2.4.0 rejects list limits above 200; smaller page sizes pass through unchanged.
            ("2.4.0", "Customers", False, None, None, {"limit": 100}),
            ("2.4.0", "Events", False, None, None, {"limit": 200}),
            ("2.4.0", "Invoices", False, None, None, {"limit": 200}),
            (
                "2.4.0",
                "Events",
                True,
                "timestamp",
                WATERMARK_MS,
                {"limit": 200, "custom_range": {"start": WATERMARK_MS}},
            ),
            ("2.4.0", "Coupons", False, None, None, {}),
        ],
    )
    def test_body_shape(
        self,
        api_version: str,
        endpoint: str,
        should_use_incremental_field: bool,
        incremental_field: Optional[str],
        last_value: Optional[Any],
        expected: dict[str, Any],
    ) -> None:
        body = _build_request_body(
            AUTUMN_ENDPOINTS[endpoint],
            api_version,
            should_use_incremental_field,
            incremental_field,
            last_value,
        )
        assert body == expected

    def test_datetime_watermark_is_coerced_to_epoch_ms(self) -> None:
        body = _build_request_body(
            AUTUMN_ENDPOINTS["Events"],
            "2.3.0",
            True,
            "timestamp",
            datetime(2024, 1, 1, tzinfo=UTC),
        )
        assert body["custom_range"] == {"start": WATERMARK_MS}


class TestAutumnSourceBehavior:
    @staticmethod
    def _driver() -> SourceDriver:
        return SourceDriver(AutumnSource(), AutumnSourceConfig(api_key="am_sk_test"))

    def test_fresh_run_pages_with_body_cursor_and_saves_state_after_each_page(self) -> None:
        responses = [
            ScriptedResponse(json={"list": [{"id": "cus_1"}], "next_cursor": "cursor-1"}),
            ScriptedResponse(json={"list": [{"id": "cus_2"}], "next_cursor": "cursor-2"}),
            ScriptedResponse(json={"list": [{"id": "cus_3"}], "next_cursor": None}),
        ]
        result = self._driver().run("Customers", responses, api_version="2.3.0")
        sent_bodies = [request.json() for request in result.requests]

        assert [body.get("start_cursor") for body in sent_bodies] == [None, "cursor-1", "cursor-2"]
        assert all(body["limit"] == 100 for body in sent_bodies)
        assert [row["id"] for row in result.rows] == ["cus_1", "cus_2", "cus_3"]
        assert result.saved_states == [
            AutumnResumeConfig(next_cursor="cursor-1"),
            AutumnResumeConfig(next_cursor="cursor-2"),
        ]
        assert result.raised is None

    def test_resume_seeds_paginator_with_saved_cursor(self) -> None:
        result = self._driver().run(
            "Customers",
            [ScriptedResponse(json={"list": [{"id": "cus_4"}], "next_cursor": None})],
            resume_state=AutumnResumeConfig(next_cursor="cursor-resumed"),
            api_version="2.3.0",
        )

        assert [request.json().get("start_cursor") for request in result.requests] == ["cursor-resumed"]
        assert [row["id"] for row in result.rows] == ["cus_4"]
        assert result.raised is None

    def test_incremental_events_run_carries_custom_range_on_every_page(self) -> None:
        responses = [
            ScriptedResponse(json={"list": [{"id": "evt_1", "timestamp": 1}], "next_cursor": "cursor-1"}),
            ScriptedResponse(json={"list": [{"id": "evt_2", "timestamp": 2}], "next_cursor": None}),
        ]
        result = self._driver().run(
            "Events",
            responses,
            should_use_incremental_field=True,
            db_incremental_field_last_value=WATERMARK_MS,
            incremental_field="timestamp",
            api_version="2.3.0",
        )

        assert len(result.requests) == 2
        assert all(request.json()["custom_range"] == {"start": WATERMARK_MS} for request in result.requests)
        assert result.raised is None

    @pytest.mark.parametrize(
        ("endpoint", "path", "first_row", "second_row"),
        [
            (
                "Licenses",
                "/v1/licenses.list",
                {"license_plan_id": "seat", "parent_plan_id": "pro", "usage": 3},
                {"license_plan_id": "seat", "parent_plan_id": "team", "usage": 1},
            ),
            (
                "LicenseAssignments",
                "/v1/licenses.list_assignments",
                {"id": "asn_1", "entity_id": "ent_a", "license_plan_id": "seat", "started_at": 1, "ended_at": None},
                {"id": "asn_2", "entity_id": "ent_b", "license_plan_id": "seat", "started_at": 2, "ended_at": None},
            ),
        ],
    )
    @pytest.mark.parametrize("api_version", ["2.3.0", "2.4.0"])
    def test_customer_fan_out_walks_every_customer_page(
        self,
        api_version: str,
        endpoint: str,
        path: str,
        first_row: dict[str, Any],
        second_row: dict[str, Any],
    ) -> None:
        responses = [
            ScriptedResponse(json={"list": [{"id": "cus_1"}, {"id": None}], "next_cursor": "cursor-1"}),
            ScriptedResponse(json={"list": [first_row]}),
            ScriptedResponse(json={"list": [{"id": "cus_2"}, {"id": "cus_3"}], "next_cursor": None}),
            ScriptedResponse(json={"list": []}),
            ScriptedResponse(json={"list": [second_row]}),
        ]
        result = self._driver().run(endpoint, responses, api_version=api_version)

        assert [(request.path, request.json()) for request in result.requests] == [
            ("/v1/customers.list", {"limit": 100}),
            (path, {"customer_id": "cus_1"}),
            ("/v1/customers.list", {"limit": 100, "start_cursor": "cursor-1"}),
            (path, {"customer_id": "cus_2"}),
            (path, {"customer_id": "cus_3"}),
        ]
        assert all(request.headers["x-api-version"] == api_version for request in result.requests)
        assert result.rows == [
            {**first_row, "customer_id": "cus_1"},
            {**second_row, "customer_id": "cus_3"},
        ]
        assert result.saved_states == [
            AutumnResumeConfig(next_cursor=None, last_customer_id="cus_1"),
            AutumnResumeConfig(next_cursor="cursor-1", last_customer_id="cus_2"),
            AutumnResumeConfig(next_cursor="cursor-1", last_customer_id="cus_3"),
        ]
        assert result.raised is None

    @pytest.mark.parametrize(
        ("page_ids", "expected_customer_ids"),
        [
            (["cus_2", "cus_3", "cus_4"], ["cus_4"]),
            # cus_2 was deleted after the checkpoint, so the page is replayed rather than skipping cus_3.
            (["cus_3", "cus_4"], ["cus_3", "cus_4"]),
        ],
    )
    def test_licenses_resume_skips_customers_done_before_the_checkpoint(
        self, page_ids: list[str], expected_customer_ids: list[str]
    ) -> None:
        responses = [
            ScriptedResponse(json={"list": [{"id": customer_id} for customer_id in page_ids], "next_cursor": None}),
            *[ScriptedResponse(json={"list": []}) for _ in expected_customer_ids],
        ]
        state = AutumnResumeConfig(next_cursor="cursor-1", last_customer_id="cus_3")
        if page_ids[0] == "cus_3":
            state = AutumnResumeConfig(next_cursor="cursor-1", last_customer_id="cus_2")
        result = self._driver().run("Licenses", responses, resume_state=state, api_version="2.4.0")

        assert result.requests[0].json() == {"limit": 100, "start_cursor": "cursor-1"}
        assert [request.json()["customer_id"] for request in result.requests[1:]] == expected_customer_ids
        assert result.raised is None

    def test_licenses_repeated_customer_cursor_fails_instead_of_looping(self) -> None:
        responses = [
            ScriptedResponse(json={"list": [], "next_cursor": "cursor-1"}),
            ScriptedResponse(json={"list": [], "next_cursor": "cursor-1"}),
        ]
        result = self._driver().run("Licenses", responses, api_version="2.4.0")

        assert len(result.requests) == 2
        assert isinstance(result.raised, ValueError)

    def test_balance_ledger_pages_each_balance_feature_of_each_customer(self) -> None:
        responses = [
            ScriptedResponse(
                json={
                    "list": [
                        {"id": "cus_1", "balances": {"messages": {}, "credits": {}}},
                        {"id": "cus_2", "balances": {}},
                    ],
                    "next_cursor": None,
                }
            ),
            ScriptedResponse(json={"list": [{"id": "hist_1"}], "has_more": True, "next_cursor": "ledger-1"}),
            ScriptedResponse(json={"list": [{"id": "hist_2"}], "has_more": False, "next_cursor": None}),
            ScriptedResponse(json={"list": [{"id": "hist_1"}], "has_more": False, "next_cursor": None}),
        ]
        result = self._driver().run("BalanceLedger", responses, api_version="2.4.0")

        assert [(request.path, request.json()) for request in result.requests] == [
            ("/v1/customers.list", {"limit": 100}),
            ("/v1/balances.list_ledger", {"customer_id": "cus_1", "feature_id": "credits", "limit": 200}),
            (
                "/v1/balances.list_ledger",
                {"customer_id": "cus_1", "feature_id": "credits", "limit": 200, "start_cursor": "ledger-1"},
            ),
            ("/v1/balances.list_ledger", {"customer_id": "cus_1", "feature_id": "messages", "limit": 200}),
        ]
        assert result.rows == [
            {"id": "hist_1", "customer_id": "cus_1", "balance_feature_id": "credits"},
            {"id": "hist_2", "customer_id": "cus_1", "balance_feature_id": "credits"},
            {"id": "hist_1", "customer_id": "cus_1", "balance_feature_id": "messages"},
        ]
        # One batch per customer: the checkpoint marks a customer done, so a page yielded before
        # the rest of its ledger would be read again after a hand-off.
        assert len(result.items) == 1
        assert result.saved_states == [
            AutumnResumeConfig(next_cursor=None, last_customer_id="cus_1"),
            AutumnResumeConfig(next_cursor=None, last_customer_id="cus_2"),
        ]
        assert result.raised is None

    def test_balance_ledger_on_api_version_2_3_fails_before_any_request(self) -> None:
        result = self._driver().run("BalanceLedger", [], api_version="2.3.0")

        assert result.requests == []
        assert isinstance(result.raised, ValueError)
        assert str(result.raised).startswith(UNSUPPORTED_API_VERSION_PREFIX)

    @pytest.mark.parametrize(
        ("endpoint", "selector", "row_id"),
        [
            ("Coupons", "coupons", "coupon_1"),
            ("FeatureGrants", "feature_grants", "grant_1"),
            ("ReferralPrograms", "list", "refer_a_friend"),
        ],
    )
    def test_single_page_endpoints_issue_one_request_and_select_their_root_array(
        self, endpoint: str, selector: str, row_id: str
    ) -> None:
        payload = {
            "coupons": [{"id": "coupon_1"}],
            "feature_grants": [{"id": "grant_1"}],
            "list": [{"id": "refer_a_friend", "reward_id": "bonus_credits", "created_at": 1700000000000}],
        }
        result = self._driver().run(
            endpoint,
            [ScriptedResponse(json=payload)],
            api_version="2.3.0",
        )

        assert len(result.requests) == 1
        assert result.requests[0].json() == {}
        assert result.rows == payload[selector]
        assert [row["id"] for row in result.rows] == [row_id]
        assert result.saved_states == []
        assert result.raised is None

    @pytest.mark.parametrize(
        ("api_version", "expected_limit"),
        [
            ("2.3.0", 1000),
            ("2.4.0", 200),
        ],
    )
    def test_pinned_version_reaches_the_request(self, api_version: str, expected_limit: int) -> None:
        result = self._driver().run(
            "Events", [ScriptedResponse(json={"list": [], "next_cursor": None})], api_version=api_version
        )

        assert [request.headers["x-api-version"] for request in result.requests] == [api_version]
        assert [request.json()["limit"] for request in result.requests] == [expected_limit]
        assert result.raised is None

    @pytest.mark.parametrize(
        ("endpoint", "expected_primary_keys", "expected_sort_mode"),
        [
            ("Customers", ["id"], "asc"),
            ("Events", ["id"], "desc"),
            # Entity ids are only unique within their parent customer.
            ("Entities", ["customer_id", "id"], "asc"),
        ],
    )
    def test_source_response_keys_and_sort_mode(
        self, endpoint: str, expected_primary_keys: list[str], expected_sort_mode: str
    ) -> None:
        result = self._driver().run(endpoint, [ScriptedResponse(json={"list": [], "next_cursor": None})])

        assert result.response is not None
        assert result.response.primary_keys == expected_primary_keys
        assert result.response.sort_mode == expected_sort_mode
        assert result.raised is None


class TestValidateCredentials:
    @pytest.mark.parametrize(
        ("status_code", "expected_valid", "api_version"),
        [
            (200, True, "2.3.0"),
        ],
    )
    def test_status_code_mapping(self, status_code: int, expected_valid: bool, api_version: str) -> None:
        with scripted_network([ScriptedResponse(status=status_code, json={})]) as network:
            valid, error = validate_credentials("am_sk_test", api_version)

        assert valid is expected_valid
        assert (error is None) is expected_valid
        assert len(network.requests_log) == 1
        request = network.requests_log[0]
        assert request.method == "POST"
        assert request.path == "/v1/customers.list"
        assert request.headers["authorization"] == "Bearer am_sk_test"
        assert request.headers["x-api-version"] == api_version
        assert request.json() == {"limit": 1}
