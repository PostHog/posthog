from datetime import UTC, date, datetime
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from requests import Request

from products.warehouse_sources.sources.sdk import TemporaryHostResolutionError, TrackedHTTPAdapter
from products.warehouse_sources.sources.sdk.internals import table_from_py_list
from products.warehouse_sources.sources.sdk.testing import HostResolution, ScriptedResponse, SourceDriver
from products.warehouse_sources.sources.woocommerce._config import WooCommerceSourceConfig
from products.warehouse_sources.sources.woocommerce.settings import WEBHOOK_TOPICS
from products.warehouse_sources.sources.woocommerce.source import WooCommerceSource
from products.warehouse_sources.sources.woocommerce.woocommerce import (
    DEFAULT_PER_PAGE,
    WOOCOMMERCE_USER_AGENT,
    WooCommerceAuth,
    WooCommercePaginator,
    WooCommerceResumeConfig,
    _HostGuardedAdapter,
    _make_guarded_session,
    _to_woocommerce_datetime,
    create_webhook,
    delete_webhook,
    get_external_webhook_info,
    normalize_store_url,
    validate_credentials,
    webhook_table_transformer,
)


class TestNormalizeStoreUrl:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("https://example.com", "https://example.com"),
            ("https://example.com/", "https://example.com"),
            ("http://example.com", "https://example.com"),
            ("example.com", "https://example.com"),
            ("  https://example.com/  ", "https://example.com"),
            ("https://shop.example.com/store", "https://shop.example.com/store"),
        ],
    )
    def test_normalize(self, raw: str, expected: str) -> None:
        assert normalize_store_url(raw) == expected


class TestToWooCommerceDatetime:
    @pytest.mark.parametrize(
        "value, expected",
        [
            (None, None),
            ("2024-01-01T00:00:00", "2024-01-01T00:00:00"),
            (datetime(2024, 1, 2, 3, 4, 5), "2024-01-02T03:04:05"),
            (datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC), "2024-01-02T03:04:05"),
            (date(2024, 5, 6), "2024-05-06T00:00:00"),
        ],
    )
    def test_format(self, value: Any, expected: Any) -> None:
        assert _to_woocommerce_datetime(value) == expected


class TestWooCommercePaginator:
    def _response(self, total_pages: int | None) -> MagicMock:
        response = MagicMock()
        response.headers = {} if total_pages is None else {"X-WP-TotalPages": str(total_pages)}
        return response

    def test_stops_on_empty_page(self) -> None:
        paginator = WooCommercePaginator()
        paginator.update_state(self._response(total_pages=5), data=[])
        assert paginator.has_next_page is False

    def test_fallback_continues_on_full_page_without_header(self) -> None:
        paginator = WooCommercePaginator(per_page=2)
        paginator.update_state(self._response(total_pages=None), data=[{"id": 1}, {"id": 2}])
        assert paginator.has_next_page is True
        assert paginator.page == 2

    def test_resume_state_round_trip(self) -> None:
        paginator = WooCommercePaginator()
        paginator.update_state(self._response(total_pages=10), data=[{"id": 1}])
        assert paginator.get_resume_state() == {"page": 2}

        resumed = WooCommercePaginator()
        resumed.set_resume_state({"page": 2})
        assert resumed.page == 2
        assert resumed.has_next_page is True

    def test_resume_state_none_on_terminal_page(self) -> None:
        paginator = WooCommercePaginator(page=2)
        paginator.update_state(self._response(total_pages=2), data=[{"id": 1}])
        assert paginator.get_resume_state() is None


def _make_http_response(
    body: list[dict[str, Any]], total_pages: int | None = None, status_code: int = 200
) -> ScriptedResponse:
    headers = {} if total_pages is None else {"X-WP-TotalPages": str(total_pages)}
    return ScriptedResponse(status=status_code, json=body, headers=headers)


def _driver() -> SourceDriver:
    config = WooCommerceSourceConfig(store_url="https://example.com", consumer_key="ck_test", consumer_secret="cs_test")
    return SourceDriver(WooCommerceSource(), config)


class TestWooCommerceSourceResumeBehavior:
    """End-to-end resume behaviour of ``WooCommerceSource``, driven through ``source_for_pipeline``."""

    def test_fresh_run_saves_page_after_each_non_terminal_page(self) -> None:
        result = _driver().run(
            "products",
            [
                _make_http_response([{"id": 1}], total_pages=3),
                _make_http_response([{"id": 2}], total_pages=3),
                _make_http_response([{"id": 3}], total_pages=3),
            ],
        )

        assert result.params("page") == ["1", "2", "3"]
        assert result.saved_states == [WooCommerceResumeConfig(page=2), WooCommerceResumeConfig(page=3)]

    def test_resume_seeds_paginator_with_saved_page(self) -> None:
        result = _driver().run(
            "products",
            [_make_http_response([{"id": 9}], total_pages=5)],
            resume_state=WooCommerceResumeConfig(page=5),
        )

        assert result.params("page") == ["5"]

    def test_a_run_with_no_saved_state_starts_from_the_first_page(self) -> None:
        result = _driver().run("products", [_make_http_response([{"id": 1}], total_pages=1)])

        assert result.params("page") == ["1"]

    def test_incremental_injects_modified_after_filter(self) -> None:
        result = _driver().run(
            "orders",
            [_make_http_response([{"id": 1}], total_pages=1)],
            incremental_field="date_modified_gmt",
            db_incremental_field_last_value=datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC),
        )

        first = result.requests[0]
        assert first.param("modified_after") == "2024-01-02T03:04:05"
        assert first.param("dates_are_gmt") == "true"
        assert first.param("page") == "1"
        assert first.param("per_page") == str(DEFAULT_PER_PAGE)


class TestGuardedSessionUserAgent:
    def test_sets_non_default_user_agent(self) -> None:
        # Managed WordPress hosts/WAFs block the default `python-requests` agent with a 403,
        # so every request must go out under our identifiable agent instead.
        session = _make_guarded_session(team_id=123)
        assert session.headers["User-Agent"] == WOOCOMMERCE_USER_AGENT
        assert "python-requests" not in session.headers["User-Agent"]


class TestWooCommerceAuth:
    def test_sends_query_string_credentials_and_no_authorization_header(self) -> None:
        # Auth must go in the query string with no Authorization header. A Basic header trips
        # hosts running a JWT/security plugin, which reject it with a 403 before WooCommerce
        # sees the key; reintroducing the header would break those stores again.
        prepared = Request(method="GET", url="https://example.com/wp-json/wc/v3/products", params={"page": 1}).prepare()

        WooCommerceAuth("ck_test", "cs_test")(prepared)

        assert "Authorization" not in prepared.headers
        assert prepared.url is not None
        assert "consumer_key=ck_test" in prepared.url
        assert "consumer_secret=cs_test" in prepared.url
        # Existing query params are preserved, not clobbered.
        assert "page=1" in prepared.url

    def test_secret_values_redacts_both_credentials(self) -> None:
        assert set(WooCommerceAuth("ck_test", "cs_test").secret_values()) == {"ck_test", "cs_test"}


class TestValidateCredentials:
    @pytest.mark.parametrize("status_code", [403, 404])
    def test_returns_status_code(self, status_code: int) -> None:
        with patch("products.warehouse_sources.sources.woocommerce.woocommerce._make_guarded_session") as MockSession:
            MockSession.return_value.get.return_value = MagicMock(status_code=status_code)
            assert validate_credentials("https://example.com", "ck", "cs", 123) == status_code

    def test_returns_none_on_connection_error(self) -> None:
        with patch("products.warehouse_sources.sources.woocommerce.woocommerce._make_guarded_session") as MockSession:
            MockSession.return_value.get.side_effect = Exception("boom")
            assert validate_credentials("https://example.com", "ck", "cs", 123) is None

    def test_unsafe_host_short_circuits_without_request(self) -> None:
        with (
            patch(
                "products.warehouse_sources.sources.woocommerce.woocommerce._is_host_safe",
                return_value=(False, "blocked"),
            ),
            patch("products.warehouse_sources.sources.woocommerce.woocommerce._make_guarded_session") as MockSession,
        ):
            assert validate_credentials("https://169.254.169.254", "ck", "cs", 123) is None
            MockSession.return_value.get.assert_not_called()


class TestHostGuardedAdapter:
    def _prepared(self, url: str) -> Any:
        request = MagicMock()
        request.url = url
        return request

    @pytest.mark.parametrize(
        "resolver_outcome, expected_error",
        [
            # `requests` calls `send` again for the redirect hop, so a 30x toward an
            # internal address is caught here even though the original host was safe.
            (
                {
                    "return_value": HostResolution(
                        connect_host=None, error="Hosts with internal IP addresses are not allowed"
                    )
                },
                ValueError,
            ),
            # The import pipeline retries this type without reporting it, so it must not become a ValueError.
            ({"side_effect": TemporaryHostResolutionError("example.com")}, TemporaryHostResolutionError),
        ],
    )
    def test_rejected_host_raises_before_dispatch(self, resolver_outcome: dict[str, Any], expected_error: type) -> None:
        adapter = _HostGuardedAdapter(team_id=123)
        with (
            patch(
                "products.warehouse_sources.sources.woocommerce.woocommerce.resolve_safe_host",
                **resolver_outcome,
            ),
            patch.object(TrackedHTTPAdapter, "send") as mock_super_send,
        ):
            with pytest.raises(expected_error) as exc_info:
                adapter.send(self._prepared("https://169.254.169.254/wp-json/wc/v3/products"))

        assert type(exc_info.value) is expected_error
        mock_super_send.assert_not_called()

    def test_allows_safe_host_and_delegates(self) -> None:
        adapter = _HostGuardedAdapter(team_id=123)
        sentinel = MagicMock()
        with (
            patch(
                "products.warehouse_sources.sources.woocommerce.woocommerce.resolve_safe_host",
                return_value=HostResolution(connect_host="93.184.216.34", error=None),
            ),
            patch.object(TrackedHTTPAdapter, "send", return_value=sentinel) as mock_super_send,
        ):
            result = adapter.send(self._prepared("https://example.com/wp-json/wc/v3/products"))

        assert result is sentinel
        mock_super_send.assert_called_once()


class TestSourceHostGuard:
    def test_woocommerce_source_rejects_unsafe_host(self) -> None:
        config = WooCommerceSourceConfig(store_url="https://169.254.169.254", consumer_key="ck", consumer_secret="cs")

        with patch(
            "products.warehouse_sources.sources.woocommerce.woocommerce.resolve_safe_host",
            return_value=HostResolution(connect_host=None, error="Hosts with internal IP addresses are not allowed"),
        ):
            result = SourceDriver(WooCommerceSource(), config).run("products", [])

        assert isinstance(result.raised, ValueError)
        assert "internal IP" in str(result.raised)
        assert result.requests == []

    @pytest.mark.parametrize(
        "resolver_error",
        [
            "Couldn't resolve the host 'store.example.com'. Check that it's spelled correctly and reachable from the public internet.",
            "Couldn't resolve the host because it's a short name that only works inside your own network. Use the full hostname.",
        ],
    )
    def test_unresolvable_store_host_is_not_retried(self, resolver_error: str) -> None:
        config = WooCommerceSourceConfig(store_url="https://store.example.com", consumer_key="ck", consumer_secret="cs")

        with patch(
            "products.warehouse_sources.sources.woocommerce.woocommerce.resolve_safe_host",
            return_value=HostResolution(connect_host=None, error=resolver_error),
        ):
            result = SourceDriver(WooCommerceSource(), config).run("products", [])

        assert isinstance(result.raised, ValueError)
        matches = [
            pattern for pattern in WooCommerceSource().get_non_retryable_errors() if pattern in str(result.raised)
        ]
        assert matches == ["Couldn't resolve the host"]
        assert result.requests == []


def _json_response(status_code: int, payload: Any) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.ok = 200 <= status_code < 300
    response.json.return_value = payload
    return response


class TestWebhookManagement:
    """`_make_guarded_session` is the network boundary; everything below it is mocked."""

    def _session(self, list_pages: list[Any], write_response: Any = None) -> MagicMock:
        session = MagicMock()
        session.get.side_effect = [_json_response(200, page) for page in list_pages]
        session.post.return_value = write_response or _json_response(201, {"id": 1})
        session.delete.return_value = _json_response(200, {"id": 1})
        return session

    def _patch(self, session: MagicMock) -> Any:
        return patch(
            "products.warehouse_sources.sources.woocommerce.woocommerce._make_guarded_session",
            return_value=session,
        )

    def test_create_registers_every_topic_with_one_shared_secret(self) -> None:
        # Every WooCommerce webhook subscribes to exactly one topic, and they must all carry the
        # same secret — a per-topic secret would make the hog function reject seven of eight.
        session = self._session([[]])

        with self._patch(session):
            result = create_webhook("https://example.com", "ck", "cs", 123, "https://ph.test/hook")

        assert result.success is True
        secret = result.extra_inputs["signing_secret"]
        assert secret

        posted = [call.kwargs["json"] for call in session.post.call_args_list]
        assert [payload["topic"] for payload in posted] == list(WEBHOOK_TOPICS)
        assert {payload["secret"] for payload in posted} == {secret}
        assert {payload["delivery_url"] for payload in posted} == {"https://ph.test/hook"}
        assert {payload["status"] for payload in posted} == {"active"}

    def test_create_updates_an_existing_webhook_instead_of_duplicating_it(self) -> None:
        # A retried setup (or one WooCommerce auto-disabled after five failed deliveries) must
        # re-pin the new secret on the existing hook, not leave the store with two per topic.
        existing = [{"id": 7, "topic": "order.created", "delivery_url": "https://ph.test/hook", "status": "disabled"}]
        session = self._session([existing])

        with self._patch(session):
            result = create_webhook("https://example.com", "ck", "cs", 123, "https://ph.test/hook")

        assert result.success is True
        targets = [call.args[0] for call in session.post.call_args_list]
        assert "https://example.com/wp-json/wc/v3/webhooks/7" in targets
        update = next(
            call.kwargs["json"] for call in session.post.call_args_list if call.args[0].endswith("/webhooks/7")
        )
        assert update["status"] == "active"
        assert "topic" not in update

    def test_create_rolls_back_when_one_topic_fails(self) -> None:
        # Partial registration is worse than none: setup flips every webhook-capable table to
        # webhook sync, so a table whose topic never registered would stop being polled.
        session = MagicMock()
        session.get.side_effect = [
            _json_response(200, []),
            _json_response(200, [{"id": 9, "topic": "product.created", "delivery_url": "https://ph.test/hook"}]),
        ]
        session.post.side_effect = [_json_response(201, {"id": 9}), _json_response(500, {})]
        session.delete.return_value = _json_response(200, {})

        with self._patch(session):
            result = create_webhook("https://example.com", "ck", "cs", 123, "https://ph.test/hook")

        assert result.success is False
        assert result.extra_inputs == {}
        session.delete.assert_called_once()
        assert session.delete.call_args.args[0].endswith("/webhooks/9")

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_create_reports_a_read_only_key_as_a_permission_problem(self, status_code: int) -> None:
        # Webhook management needs Read/Write; the source itself only asks for Read, so this is
        # the expected failure and the message has to say how to fix it.
        session = self._session([[]], write_response=_json_response(status_code, {}))
        session.get.side_effect = [_json_response(200, []), _json_response(200, [])]

        with self._patch(session):
            result = create_webhook("https://example.com", "ck", "cs", 123, "https://ph.test/hook")

        assert result.success is False
        assert result.error is not None
        assert "Read/Write" in result.error

    def test_info_reports_the_unhealthy_topic_not_the_first_one(self) -> None:
        # WooCommerce disables one webhook at a time after five failures, so an "active" first
        # row would hide a topic that has stopped delivering.
        session = self._session(
            [
                [
                    {"id": 1, "topic": "order.created", "delivery_url": "https://ph.test/hook", "status": "active"},
                    {"id": 2, "topic": "order.updated", "delivery_url": "https://ph.test/hook", "status": "disabled"},
                ]
            ]
        )

        with self._patch(session):
            info = get_external_webhook_info("https://example.com", "ck", "cs", 123, "https://ph.test/hook")

        assert info.exists is True
        assert info.status == "disabled"
        assert info.enabled_events == ["order.created", "order.updated"]

    def test_info_reports_absence_when_no_webhook_targets_us(self) -> None:
        session = self._session([[{"id": 1, "topic": "order.created", "delivery_url": "https://someone-else.test"}]])

        with self._patch(session):
            info = get_external_webhook_info("https://example.com", "ck", "cs", 123, "https://ph.test/hook")

        assert info.exists is False

    @pytest.mark.parametrize("operation", [create_webhook, delete_webhook, get_external_webhook_info])
    @pytest.mark.parametrize(
        "resolver_outcome",
        [
            {"return_value": HostResolution(connect_host=None, error="blocked")},
            {"side_effect": TemporaryHostResolutionError("example.com")},
        ],
    )
    def test_unsafe_host_never_reaches_the_network(self, operation: Any, resolver_outcome: dict[str, Any]) -> None:
        with (
            patch(
                "products.warehouse_sources.sources.woocommerce.woocommerce.resolve_safe_host",
                **resolver_outcome,
            ),
            patch("products.warehouse_sources.sources.woocommerce.woocommerce._make_guarded_session") as MockSession,
        ):
            result = operation("https://169.254.169.254", "ck", "cs", 123, "https://ph.test/hook")

        assert getattr(result, "success", None) is not True
        MockSession.assert_not_called()


class TestWebhookTableTransformer:
    def _row(self, row_id: int, modified: str | None, status: str) -> dict[str, Any]:
        return {"id": row_id, "date_modified_gmt": modified, "status": status}

    def test_keeps_only_the_latest_delivery_per_id(self) -> None:
        # Delta merge dedupes across syncs but not within one batch, so a `created` followed by
        # an `updated` for the same order would otherwise both reach the merge.
        table = table_from_py_list(
            [
                self._row(1, "2026-05-01T10:00:00", "pending"),
                self._row(1, "2026-05-01T12:00:00", "completed"),
                self._row(2, "2026-05-01T09:00:00", "processing"),
            ]
        )

        result = webhook_table_transformer(table).to_pylist()

        assert sorted(row["id"] for row in result) == [1, 2]
        assert next(row for row in result if row["id"] == 1)["status"] == "completed"

    def test_empty_batch_passes_through(self) -> None:
        table = table_from_py_list([])
        assert webhook_table_transformer(table).num_rows == 0
