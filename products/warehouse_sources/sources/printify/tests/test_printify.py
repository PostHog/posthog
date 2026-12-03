from collections.abc import Callable
from typing import Any

import pytest
from unittest.mock import MagicMock

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.printify import printify
from products.warehouse_sources.sources.printify._config import PrintifySourceConfig
from products.warehouse_sources.sources.printify.printify import PrintifyResumeConfig, PrintifyRetryableError
from products.warehouse_sources.sources.printify.settings import ENDPOINTS, PRINTIFY_ENDPOINTS
from products.warehouse_sources.sources.printify.source import PrintifySource
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    UnexpectedRequest,
    always,
)

# Call the undecorated function so the tenacity retry/backoff wrapper doesn't slow failure-path tests.
_fetch_page_unwrapped = printify._fetch_page.__wrapped__  # type: ignore[attr-defined]

# (path, page) -> (body, has_more), the shape the vendor answers per request. Unpaginated bodies are
# returned as-is; a body of None answers 404, and an int body answers that HTTP status.
_Pages = dict[tuple[str, int | None], tuple[Any, bool]]


def _script(pages: _Pages) -> Callable[[RecordedRequest], ScriptedResponse]:
    """Answer each (path, page) from `pages`. A request for a page that is not listed fails the run."""

    def respond(request: RecordedRequest) -> ScriptedResponse:
        page = request.param("page")
        key = (request.path.removeprefix("/v1"), int(page) if page is not None else None)
        if key not in pages:
            raise UnexpectedRequest(f"the script has no page for {key}")
        items, has_more = pages[key]
        if items is None:
            return ScriptedResponse(status=404, json={"error": "Not found"})
        if isinstance(items, int):
            return ScriptedResponse(status=items, json={"errors": {"reason": "Unprocessable"}})
        if key[1] is None:
            return ScriptedResponse(json=items)
        current = key[1]
        return ScriptedResponse(
            json={"current_page": current, "last_page": current + 1 if has_more else current, "data": items}
        )

    return respond


def _driver() -> SourceDriver:
    return SourceDriver(PrintifySource(), PrintifySourceConfig(api_key="printify-key"))


class TestFetchPage:
    def _session_returning(
        self,
        status_code: int,
        body: Any = None,
        url: str = "https://api.printify.com/v1/shops.json",
        reason: str = "Error",
    ) -> MagicMock:
        response = MagicMock()
        response.status_code = status_code
        response.ok = status_code < 400
        response.json.return_value = body if body is not None else []
        response.text = ""
        response.url = url
        response.reason = reason
        session = MagicMock()
        session.get.return_value = response
        return session

    @parameterized.expand([("rate_limited", 429), ("server_error", 500), ("bad_gateway", 503)])
    def test_retryable_statuses_raise_retryable_error(self, _name: str, status: int) -> None:
        session = self._session_returning(status)
        with pytest.raises(PrintifyRetryableError):
            _fetch_page_unwrapped(session, "/shops.json", None, None, MagicMock())

    @parameterized.expand([("unauthorized", 401), ("forbidden", 403), ("not_found", 404)])
    def test_client_errors_raise_http_error(self, _name: str, status: int) -> None:
        session = self._session_returning(status)
        with pytest.raises(requests.HTTPError):
            _fetch_page_unwrapped(session, "/shops.json", None, None, MagicMock())

    def test_client_error_scrubs_query_string_and_keeps_non_retryable_prefix(self) -> None:
        # Printify authenticates via header today, but a redirect or future query-param auth must
        # never land in the rebuilt HTTPError (surfaced as the schema's latest_error). The status
        # and host prefix stays stable so get_non_retryable_errors() still matches.
        session = self._session_returning(
            401, url="https://api.printify.com/v1/shops.json?token=SECRET&page=1", reason="Unauthorized"
        )
        with pytest.raises(requests.HTTPError) as exc:
            _fetch_page_unwrapped(session, "/shops.json", 1, None, MagicMock())
        assert str(exc.value) == "401 Client Error: Unauthorized for url: https://api.printify.com/v1/shops.json"

    @parameterized.expand(
        [
            ("mid_pagination", {"current_page": 1, "last_page": 3, "data": [{"id": "a"}]}, True),
            ("last_page", {"current_page": 3, "last_page": 3, "data": [{"id": "a"}]}, False),
            ("empty_page", {"current_page": 1, "last_page": 3, "data": []}, False),
            ("next_url_fallback", {"data": [{"id": "a"}], "next_page_url": "https://api.printify.com/?page=2"}, True),
            ("null_next_url_fallback", {"data": [{"id": "a"}], "next_page_url": None}, False),
        ]
    )
    def test_paginator_termination(self, _name: str, body: dict, expected_has_more: bool) -> None:
        session = self._session_returning(200, body)
        items, has_more = _fetch_page_unwrapped(session, "/shops/1/products.json", 1, 100, MagicMock())
        assert items == body["data"]
        assert has_more is expected_has_more

    @parameterized.expand(
        [
            ("string_body", "nope"),
            ("dict_without_data", {"error": "oops"}),
            ("data_not_a_list", {"data": {"id": 1}}),
        ]
    )
    def test_malformed_payload_is_retryable(self, _name: str, body: Any) -> None:
        session = self._session_returning(200, body)
        with pytest.raises(PrintifyRetryableError):
            _fetch_page_unwrapped(session, "/shops/1/products.json", 1, 100, MagicMock())

    @parameterized.expand(
        [
            ("page_and_limit", 2, 100, {"page": 2, "limit": 100}),
            ("page_without_limit", 2, None, {"page": 2}),
            ("no_pagination_params", None, None, None),
        ]
    )
    def test_request_params(self, _name: str, page: int | None, limit: int | None, expected: dict | None) -> None:
        session = self._session_returning(200, [])
        _fetch_page_unwrapped(session, "/shops/1/orders.json", page, limit, MagicMock())
        _, kwargs = session.get.call_args
        assert kwargs["params"] == expected


class TestGetRows:
    @staticmethod
    def _run(pages: _Pages, endpoint: str, resume_state: PrintifyResumeConfig | None = None) -> DriveResult:
        result = _driver().run(endpoint, _script(pages), resume_state=resume_state)
        assert result.raised is None
        return result

    def test_shop_fanout_injects_shop_id_into_rows(self) -> None:
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}, {"id": 222}], False),
            ("/shops/111/products.json", 1): ([{"id": "p1"}], False),
            ("/shops/222/products.json", 1): ([{"id": "p2"}], False),
        }
        result = self._run(pages, "products")
        assert result.rows == [{"id": "p1", "shop_id": 111}, {"id": "p2", "shop_id": 222}]

    def test_webhook_rows_keep_api_shop_id_and_drop_signing_secret(self) -> None:
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}], False),
            ("/shops/111/webhooks.json", None): ([{"id": "w1", "shop_id": "111", "secret": "whsec_123"}], False),
        }
        result = self._run(pages, "webhooks")
        # The signing secret must never reach the warehouse — a reader could forge webhook requests.
        assert result.rows == [{"id": "w1", "shop_id": "111"}]

    def test_paginated_fanout_saves_state_after_each_page(self) -> None:
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}], False),
            ("/shops/111/products.json", 1): ([{"id": "p1"}], True),
            ("/shops/111/products.json", 2): ([{"id": "p2"}], False),
        }
        result = self._run(pages, "products")
        assert [r["id"] for r in result.rows] == ["p1", "p2"]
        assert [(s.shop_id, s.page) for s in result.saved_states] == [(111, 2)]

    def test_resume_skips_earlier_shops_and_starts_at_saved_page(self) -> None:
        # Pages for shop 111 (and pages 1-2 of shop 222) are deliberately absent — fetching them
        # would fail the run, proving the resume path never re-fetches them.
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}, {"id": 222}, {"id": 333}], False),
            ("/shops/222/products.json", 3): ([{"id": "p3"}], False),
            ("/shops/333/products.json", 1): ([{"id": "p4"}], False),
        }
        result = self._run(pages, "products", PrintifyResumeConfig(shop_id=222, page=3))
        assert [r["id"] for r in result.rows] == ["p3", "p4"]
        assert result.paths == ["/v1/shops.json", "/v1/shops/222/products.json", "/v1/shops/333/products.json"]

    def test_resume_with_vanished_shop_restarts_from_first_shop(self) -> None:
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}], False),
            ("/shops/111/products.json", 1): ([{"id": "p1"}], False),
        }
        result = self._run(pages, "products", PrintifyResumeConfig(shop_id=999, page=5))
        assert [r["id"] for r in result.rows] == ["p1"]

    def test_account_level_paginated_endpoint_resumes_from_saved_page(self) -> None:
        pages: _Pages = {
            ("/uploads.json", 2): ([{"id": "u2"}], False),
        }
        result = self._run(pages, "uploads", PrintifyResumeConfig(shop_id=None, page=2))
        assert [r["id"] for r in result.rows] == ["u2"]

    def test_account_level_paginated_endpoint_starts_from_the_first_page(self) -> None:
        pages: _Pages = {
            ("/uploads.json", 1): ([{"id": "u1"}], False),
        }
        result = self._run(pages, "uploads")
        assert [r["id"] for r in result.rows] == ["u1"]

    def test_non_paginated_account_endpoint_yields_once_without_state(self) -> None:
        pages: _Pages = {
            ("/catalog/blueprints.json", None): ([{"id": 5}, {"id": 6}], False),
        }
        result = self._run(pages, "blueprints")
        assert [r["id"] for r in result.rows] == [5, 6]
        assert result.saved_states == []

    def test_non_paginated_fanout_saves_state_per_shop(self) -> None:
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}, {"id": 222}], False),
            ("/shops/111/webhooks.json", None): ([{"id": "w1"}], False),
            ("/shops/222/webhooks.json", None): ([], False),
        }
        result = self._run(pages, "webhooks")
        assert [(s.shop_id, s.page) for s in result.saved_states] == [(111, 1), (222, 1)]


class TestFanOut:
    @staticmethod
    def _run(pages: _Pages, endpoint: str, resume_state: PrintifyResumeConfig | None = None) -> DriveResult:
        result = _driver().run(endpoint, _script(pages), resume_state=resume_state)
        assert result.raised is None
        return result

    _SHOPS_WITH_PRODUCTS: _Pages = {
        ("/shops.json", None): ([{"id": 111}, {"id": 222}], False),
        ("/shops/111/products.json", 1): (
            [
                {"id": "p1", "blueprint_id": 6, "print_provider_id": 3},
                {"id": "p2", "blueprint_id": 5, "print_provider_id": 9},
            ],
            True,
        ),
        ("/shops/111/products.json", 2): ([{"id": "p3", "blueprint_id": 6, "print_provider_id": 3}], False),
        ("/shops/222/products.json", 1): ([{"id": "p4", "blueprint_id": 6, "print_provider_id": None}], False),
    }

    @parameterized.expand(
        [
            ("from_the_start", None, [3, 7]),
            ("resume_after_saved_blueprint", PrintifyResumeConfig(blueprint_id=3), [7]),
        ]
    )
    def test_blueprint_fan_out_walks_sorted_blueprints_and_skips_404(
        self, _name: str, resume: PrintifyResumeConfig | None, expected_blueprints: list[int]
    ) -> None:
        pages: _Pages = {
            ("/catalog/blueprints.json", None): ([{"id": 7}, {"id": 3}, {"id": 5}], False),
            ("/catalog/blueprints/3/print_providers.json", None): ([{"id": 1, "title": "DJ"}], False),
            ("/catalog/blueprints/5/print_providers.json", None): (None, False),
            ("/catalog/blueprints/7/print_providers.json", None): ([{"id": 1, "title": "DJ"}], False),
        }
        result = self._run(pages, "blueprint_print_providers", resume)
        assert [(r["blueprint_id"], r["id"]) for r in result.rows] == [(b, 1) for b in expected_blueprints]
        if resume is None:
            assert [s.blueprint_id for s in result.saved_states] == [3, 5, 7]

    def test_catalog_pair_fan_out_requests_each_product_pair_once(self) -> None:
        pages: _Pages = {
            **self._SHOPS_WITH_PRODUCTS,
            ("/catalog/blueprints/5/print_providers/9/variants.json", None): (
                {"id": 9, "variants": [{"id": 501, "title": "Black / S"}]},
                False,
            ),
            ("/catalog/blueprints/6/print_providers/3/variants.json", None): (
                {"id": 3, "variants": [{"id": 601, "title": "White / M"}, {"id": 602, "title": "White / L"}]},
                False,
            ),
        }
        result = self._run(pages, "catalog_variants")
        assert [(r["blueprint_id"], r["print_provider_id"], r["id"]) for r in result.rows] == [
            (5, 9, 501),
            (6, 3, 601),
            (6, 3, 602),
        ]
        variant_requests = [r for r in result.requests if r.path.endswith("variants.json")]
        assert [r.param("show-out-of-stock") for r in variant_requests] == ["1", "1"]

    def test_catalog_pair_fan_out_resumes_after_saved_pair(self) -> None:
        pages: _Pages = {
            **self._SHOPS_WITH_PRODUCTS,
            ("/catalog/blueprints/6/print_providers/3/variants.json", None): (
                {"id": 3, "variants": [{"id": 601}]},
                False,
            ),
        }
        result = self._run(pages, "catalog_variants", PrintifyResumeConfig(blueprint_id=5, print_provider_id=9))
        assert [r["id"] for r in result.rows] == [601]

    def test_shipping_profiles_explode_to_one_row_per_variant_and_country(self) -> None:
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}], False),
            ("/shops/111/products.json", 1): ([{"id": "p1", "blueprint_id": 6, "print_provider_id": 3}], False),
            ("/catalog/blueprints/6/print_providers/3/shipping.json", None): (
                {
                    "handling_time": {"value": 30, "unit": "day"},
                    "profiles": [
                        {
                            "variant_ids": [601, 602],
                            "first_item": {"cost": 450, "currency": "USD"},
                            "additional_items": {"cost": 0, "currency": "USD"},
                            "countries": ["US", "CA"],
                        },
                        {
                            "variant_ids": [601],
                            "first_item": {"cost": 999, "currency": "USD"},
                            "additional_items": {"cost": 0, "currency": "USD"},
                            "countries": ["US", "REST_OF_THE_WORLD"],
                        },
                    ],
                },
                False,
            ),
        }
        result = self._run(pages, "catalog_shipping_rates")
        assert [(r["variant_id"], r["country"], r["first_item"]["cost"]) for r in result.rows] == [
            (601, "US", 450),
            (601, "CA", 450),
            (602, "US", 450),
            (602, "CA", 450),
            (601, "REST_OF_THE_WORLD", 999),
        ]
        assert all(r["handling_time"] == {"value": 30, "unit": "day"} for r in result.rows)

    def test_product_gpsr_yields_one_row_per_product_with_sections(self) -> None:
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}], False),
            ("/shops/111/products.json", 1): ([{"id": "p1"}, {"id": "p2"}], True),
            ("/shops/111/products.json", 2): ([{"id": "p3"}], False),
            ("/shops/111/products/p1/gpsr.json", None): ([{"title": "Care instructions", "text": "Wash"}], False),
            ("/shops/111/products/p2/gpsr.json", None): ([], False),
            ("/shops/111/products/p3/gpsr.json", None): (None, False),
        }
        result = self._run(pages, "product_gpsr")
        assert result.rows == [
            {"shop_id": 111, "product_id": "p1", "sections": [{"title": "Care instructions", "text": "Wash"}]}
        ]
        assert [(s.shop_id, s.page, s.product_id) for s in result.saved_states] == [
            (111, 1, "p1"),
            (111, 1, "p2"),
            (111, 2, "p3"),
        ]

    _CHILD_PATHS = {
        "product_gpsr": ("/shops/111/products.json", "product_id", "/shops/111/products/{id}/gpsr.json"),
        "order_support_requests": ("/shops/111/orders.json", "order_id", "/shops/111/orders/{id}/support-requests"),
    }

    @parameterized.expand(
        [
            (
                "product_checkpoint_present",
                "product_gpsr",
                ["p3", "p1", "p2"],
                PrintifyResumeConfig(shop_id=111, page=1, product_id="p2"),
                ["p3"],
            ),
            (
                "product_checkpoint_deleted",
                "product_gpsr",
                ["p3", "p1"],
                PrintifyResumeConfig(shop_id=111, page=1, product_id="p2"),
                ["p3"],
            ),
            (
                "order_checkpoint_present",
                "order_support_requests",
                ["p3", "p1", "p2"],
                PrintifyResumeConfig(shop_id=111, page=1, order_id="p2"),
                ["p3"],
            ),
            (
                "order_checkpoint_deleted",
                "order_support_requests",
                ["p3", "p1"],
                PrintifyResumeConfig(shop_id=111, page=1, order_id="p2"),
                ["p3"],
            ),
            # Each fan-out reads only its own parent's checkpoint, so a product id must not skip orders.
            (
                "order_ignores_product_checkpoint",
                "order_support_requests",
                ["p3", "p1"],
                PrintifyResumeConfig(shop_id=111, page=1, product_id="p2"),
                ["p1", "p3"],
            ),
        ]
    )
    def test_shop_child_fan_out_resumes_after_saved_parent_on_saved_page(
        self, _name: str, endpoint: str, page_ids: list[str], resume: PrintifyResumeConfig, expected: list[str]
    ) -> None:
        parent_path, parent_key, child_path = self._CHILD_PATHS[endpoint]
        # Only the expected parents' child pages exist, so fetching a finished parent again fails the run.
        child_body: dict[str, Any] = {
            "product_gpsr": [{"title": "Warnings"}],
            "order_support_requests": {"data": [{"id": "sr"}]},
        }
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}], False),
            (parent_path, 1): ([{"id": parent_id} for parent_id in page_ids], False),
            **{(child_path.format(id=parent_id), None): (child_body[endpoint], False) for parent_id in expected},
        }
        result = self._run(pages, endpoint, resume)
        assert [r[parent_key] for r in result.rows] == expected

    def test_order_support_requests_unwrap_data_per_order_and_skip_missing_orders(self) -> None:
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}], False),
            ("/shops/111/orders.json", 1): ([{"id": "o2"}, {"id": "o1"}], True),
            ("/shops/111/orders.json", 2): ([{"id": "o3"}], False),
            ("/shops/111/orders/o1/support-requests", None): (
                {
                    "data": [
                        {"id": "sr-a", "order_id": "o1", "type": "order_refund", "status": "in_progress"},
                        {"id": "sr-b", "order_id": "o1", "type": "order_reprint", "status": "resolved"},
                    ]
                },
                False,
            ),
            ("/shops/111/orders/o2/support-requests", None): ({"data": []}, False),
            ("/shops/111/orders/o3/support-requests", None): (None, False),
        }
        result = self._run(pages, "order_support_requests")
        assert [(r["shop_id"], r["order_id"], r["id"], r["type"]) for r in result.rows] == [
            (111, "o1", "sr-a", "order_refund"),
            (111, "o1", "sr-b", "order_reprint"),
        ]
        assert [(s.shop_id, s.page, s.order_id, s.product_id) for s in result.saved_states] == [
            (111, 1, "o1", None),
            (111, 1, "o2", None),
            (111, 2, "o3", None),
        ]

    @parameterized.expand(
        [
            (
                "guide",
                {"sizes": ["S", "M"], "types": [{"name": "Width", "units": "in", "ranges": [{"from": "18"}]}]},
                [
                    {
                        "blueprint_id": 3,
                        "sizes": ["S", "M"],
                        "types": [{"name": "Width", "units": "in", "ranges": [{"from": "18"}]}],
                    }
                ],
            ),
            (
                "sizes_without_types",
                {"sizes": ["One size"], "types": []},
                [{"blueprint_id": 3, "sizes": ["One size"], "types": []}],
            ),
            ("no_guide_defined", {"sizes": [], "types": []}, []),
            ("missing_blueprint", None, []),
        ]
    )
    def test_blueprint_size_guide_rows(self, _name: str, body: Any, expected: list[dict[str, Any]]) -> None:
        pages: _Pages = {
            ("/catalog/blueprints.json", None): ([{"id": 3}], False),
            ("/catalog/blueprints/3/size_guide.json", None): (body, False),
        }
        result = self._run(pages, "blueprint_size_guides")
        assert result.rows == expected

    @parameterized.expand(
        [
            ("personalization_unresolvable_product_is_skipped", "product_personalization_options", 422, False),
            ("personalization_missing_product_is_skipped", "product_personalization_options", 404, False),
            ("gpsr_422_still_fails_the_sync", "product_gpsr", 422, True),
        ]
    )
    def test_product_fan_out_skip_statuses(self, _name: str, endpoint: str, status: int, raises: bool) -> None:
        child = "personalization_options.json" if endpoint == "product_personalization_options" else "gpsr.json"
        pages: _Pages = {
            ("/shops.json", None): ([{"id": 111}], False),
            ("/shops/111/products.json", 1): ([{"id": "p1"}, {"id": "p2"}], False),
            (f"/shops/111/products/p1/{child}", None): (
                [
                    {
                        "field_id": "front_text",
                        "label": "Front text",
                        "type": "textbox",
                        "text_options": {"character_limit": 40},
                    },
                    {"field_id": "back_image", "label": "Back image", "type": "image"},
                ],
                False,
            ),
            (f"/shops/111/products/p2/{child}", None): (status, False),
        }
        result = _driver().run(endpoint, _script(pages))
        if raises:
            assert isinstance(result.raised, requests.HTTPError)
            return
        assert result.raised is None
        assert [(r["shop_id"], r["product_id"], r["field_id"], r["type"]) for r in result.rows] == [
            (111, "p1", "front_text", "textbox"),
            (111, "p1", "back_image", "image"),
        ]


class TestPrintifySourceResponse:
    @parameterized.expand([(e,) for e in ENDPOINTS])
    def test_source_response_shape(self, endpoint: str) -> None:
        response = _driver().run(endpoint, always(ScriptedResponse(json=[]))).response

        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == PRINTIFY_ENDPOINTS[endpoint].primary_keys

    def test_shop_scoped_endpoints_use_composite_primary_key(self) -> None:
        for config in PRINTIFY_ENDPOINTS.values():
            if config.fan_out is not None:
                continue
            expected = ["shop_id", "id"] if config.shop_scoped else ["id"]
            assert config.primary_keys == expected, config.name
